/// <reference lib="webworker" />
import {
	asyncBufferFromUrl,
	cachedAsyncBuffer,
	parquetMetadataAsync,
	parquetReadObjects
} from 'hyparquet';
import { compressors } from 'hyparquet-compressors';
import {
	months,
	officeKey,
	officeLabels,
	states,
	titleCase,
	type CompareBy,
	type Entry,
	type Filters,
	type Manifest,
	type QueryResult,
	type Series
} from './data';

type ParquetFilter = Record<string, { $eq: string } | { $in: bigint[] }>;
type Tile = { path: string; year: number; state: string; filter: ParquetFilter };

const concurrentTiles = 6;

/** YTD values are cumulative, so several selected months collapse to the latest one. */
function countedMonths(f: Filters) {
	if (!f.months.length) return new Set([0]);
	return new Set(f.metric.includes('(YTD)') ? [Math.max(...f.months)] : f.months);
}

/** Office-level tiles for every selected year and state, so office counts stay exact for any filter. */
function tiles(f: Filters, manifest: Manifest): Tile[] {
	const selectedStates = f.states.length
		? f.states
		: [...new Set(manifest.rtos.map((r) => r.state))];
	return f.years.flatMap((year) =>
		selectedStates.flatMap((state) => {
			const codes = f.rtos
				.filter((key) => key.startsWith(state + ':'))
				.map((key) => BigInt(key.split(':')[1]));
			if (f.rtos.length && !codes.length) return [];
			const filter: ParquetFilter = { Metric: { $eq: f.metric } };
			if (codes.length) filter.RTO = { $in: codes };
			return [{ path: `detail/${year}/${state}.parquet`, year, state, filter }];
		})
	);
}

const add = (totals: Map<string, number>, key: string, value: number) =>
	totals.set(key, (totals.get(key) || 0) + value);

const period = (year: number, month: number) => `${year}-${String(month).padStart(2, '0')}`;

type SeriesTotals = {
	total: number;
	offices: Set<string>;
	trend: Map<string, number>;
	byName: Map<string, number>;
	byState: Map<string, number>;
	byOffice: Map<string, number>;
};
const emptySeries = (): SeriesTotals => ({
	total: 0,
	offices: new Set(),
	trend: new Map(),
	byName: new Map(),
	byState: new Map(),
	byOffice: new Map()
});

/**
 * Splits rows into one series per compared value: selected states, RTOs and years keep their
 * selection order; months run chronologically.
 */
/** Months after this one can't have data yet, so they never become empty columns. */
const thisMonth = () => {
	const today = new Date();
	return period(today.getFullYear(), today.getMonth() + 1);
};

function seriesSplitter(by: CompareBy, f: Filters) {
	const totals = new Map<string, SeriesTotals>();
	const preset =
		by === 'state'
			? f.states
			: by === 'rto'
				? f.rtos
				: by === 'year'
					? f.years.map(String)
					: [...f.years]
							.sort((a, b) => a - b)
							.flatMap((y) => f.months.map((m) => period(y, m)))
							.filter((key) => key <= thisMonth());
	for (const key of preset) totals.set(key, emptySeries());
	const at = (key: string) => {
		let series = totals.get(key);
		if (!series) totals.set(key, (series = emptySeries()));
		return series;
	};
	const selectedMonths = new Set(f.months);
	const counted = countedMonths(f);
	const tally = (
		series: SeriesTotals,
		state: string,
		office: string,
		name: string,
		value: number
	) => {
		series.total += value;
		series.offices.add(office);
		add(series.byName, name, value);
		add(series.byState, state, value);
		add(series.byOffice, office, value);
	};
	return {
		totals,
		add(state: string, office: string, year: number, month: number, name: string, value: number) {
			const inPeriod = month > 0 && (!selectedMonths.size || selectedMonths.has(month));
			if (by === 'month') {
				if (inPeriod) tally(at(period(year, month)), state, office, name, value);
				return;
			}
			const series = at(by === 'state' ? state : by === 'rto' ? office : String(year));
			if (inPeriod) {
				const key = by === 'year' ? String(month).padStart(2, '0') : period(year, month);
				add(series.trend, key, value);
			}
			if (counted.has(month)) tally(series, state, office, name, value);
		}
	};
}

async function eachConcurrently<T>(items: T[], limit: number, run: (item: T) => Promise<void>) {
	let next = 0;
	const lanes = Array.from({ length: Math.min(limit, items.length) }, async () => {
		while (next < items.length) await run(items[next++]);
	});
	await Promise.all(lanes);
}

// Results are compact aggregates. Keep at most 12 queries, never millions of objects.
const results = new Map<string, QueryResult>();
let latest = 0;
self.onmessage = async (
	event: MessageEvent<{
		id: number;
		filters: Filters;
		compare?: CompareBy;
		manifest: Manifest;
		base: string;
	}>
) => {
	const { id, filters: f, compare, manifest, base } = event.data;
	latest = id;
	const key = JSON.stringify([f, compare]);
	try {
		if (results.has(key)) {
			self.postMessage({ id, result: results.get(key) });
			return;
		}
		const start = performance.now();
		const counted = countedMonths(f);
		const selectedMonths = new Set(f.months);
		const selectedValues = new Set(f.values);
		const multiYear = f.years.length > 1;
		const byState = new Map<string, number>(),
			byOffice = new Map<string, number>(),
			byName = new Map<string, number>(),
			trend = new Map<string, { year: number; month: number; value: number }>(),
			names = new Map<string, number>(),
			reported = new Set<string>(),
			activeOffices = new Set<string>();
		let observations = 0,
			total = 0,
			bytes = 0;
		const offices = officeLabels(manifest.rtos);
		const splitter = compare && seriesSplitter(compare, f);
		await eachConcurrently(
			tiles(f, manifest),
			concurrentTiles,
			async ({ path, year, state, filter }) => {
				if (id !== latest) return;
				const size = manifest.files[path];
				if (!size) return;
				const file = cachedAsyncBuffer(
					await asyncBufferFromUrl({
						url: new URL(base + 'data/' + path, self.location.origin).href,
						byteLength: size
					})
				);
				const metadata = await parquetMetadataAsync(file);
				let offset = 0;
				bytes += size;
				// Bounded row-group batches, column projection and metadata predicate pruning.
				for (const rg of metadata.row_groups) {
					if (id !== latest) return;
					const count = Number(rg.num_rows);
					const rows = await parquetReadObjects({
						file,
						metadata,
						compressors,
						columns: ['RTO', 'Month', 'Name', 'Count', 'Metric'],
						rowStart: offset,
						rowEnd: offset + count,
						filter
					});
					offset += count;
					for (const row of rows) {
						const name = String(row.Name),
							month = Number(row.Month),
							value = Number(row.Count);
						if (counted.has(month)) names.set(name, (names.get(name) || 0) + value);
						else if (!names.has(name)) names.set(name, 0);
						if (selectedValues.size && !selectedValues.has(name)) continue;
						const office = officeKey(state, String(row.RTO));
						splitter?.add(state, office, year, month, name, value);
						if (month > 0 && (!selectedMonths.size || selectedMonths.has(month))) {
							const key = period(year, month);
							reported.add(key);
							const point = trend.get(key) || { year, month, value: 0 };
							point.value += value;
							trend.set(key, point);
						}
						if (!counted.has(month)) continue;
						observations++;
						activeOffices.add(office);
						add(byState, state, value);
						add(byOffice, office, value);
						add(byName, name, value);
						total += value;
					}
				}
			}
		);
		if (id !== latest) return;
		const monthLabel = (year: number, month: number) =>
			multiYear ? `${months[month - 1]} ${year}` : months[month - 1];
		const trendRows = [...trend]
			.sort(([a], [b]) => a.localeCompare(b))
			.map(([period, { year, month, value }]) => ({
				key: period,
				label: monthLabel(year, month),
				value
			}));
		const entries = (totals: Map<string, number>, label: (key: string) => string): Entry[] =>
			[...totals].map(([key, value]) => ({ key, label: label(key), value }));
		const periodLabel = (key: string) => {
			const [year, month] = key.split('-').map(Number);
			return monthLabel(year, month);
		};
		const seriesLabel = (key: string) =>
			compare === 'state'
				? states[key] || key
				: compare === 'rto'
					? offices.get(key) || key
					: compare === 'year'
						? key
						: periodLabel(key);
		const series: Series[] | undefined =
			splitter &&
			[...splitter.totals]
				.sort(([a], [b]) => (compare === 'month' ? a.localeCompare(b) : 0))
				.map(([key, totals]) => ({
					key,
					label: seriesLabel(key),
					total: totals.total,
					offices: totals.offices.size,
					trend: entries(totals.trend, (k) =>
						compare === 'year' ? months[Number(k) - 1] : periodLabel(k)
					).sort((a, b) => a.key.localeCompare(b.key)),
					byName: entries(totals.byName, titleCase),
					byState: entries(totals.byState, (k) => states[k] || k),
					byOffice: entries(totals.byOffice, (k) => offices.get(k) || k)
				}));
		const result: QueryResult = {
			byState: entries(byState, (key) => states[key] || key),
			byOffice: entries(byOffice, (key) => offices.get(key) || key),
			trend: trendRows,
			byName: entries(byName, titleCase),
			names: [...names]
				.map(([name, value]) => ({ key: name, label: titleCase(name), value }))
				.sort((a, b) => b.value - a.value || a.label.localeCompare(b.label)),
			series,
			total,
			observations,
			offices: activeOffices.size,
			reportedMonths: reported.size,
			bytes,
			elapsed: performance.now() - start
		};
		results.set(key, result);
		if (results.size > 12) results.delete(results.keys().next().value!);
		self.postMessage({ id, result });
	} catch (error) {
		if (id === latest)
			self.postMessage({ id, error: error instanceof Error ? error.message : String(error) });
	}
};
