<script lang="ts">
	/* eslint-disable svelte/no-navigation-without-resolve -- Paths use the resolved base or the current resolved pathname. */
	import { SvelteURLSearchParams } from 'svelte/reactivity';
	import { onMount, untrack } from 'svelte';
	import { page } from '$app/state';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	const base = resolve('/').replace(/\/$/, '');
	import { Plot, BarX, BarY, RuleY, Pointer } from 'svelteplot';
	import Icon from './Icon.svelte';
	import Combobox from './Combobox.svelte';
	import Compare from './Compare.svelte';
	import {
		states,
		months,
		compact,
		axisTicks,
		number,
		defaultMetric,
		dimension,
		officeKey,
		officeLabels,
		compareModes,
		type CompareBy,
		type Manifest,
		type Filters,
		type QueryResult,
		type Entry,
		type Option
	} from '../data';

	type Group = 'State' | 'RTO' | 'Month' | 'Name' | 'Compare';
	type ChartId = 'region' | 'month' | 'category';
	type SortColumn = 'name' | 'value' | 'share';
	type SortDirection = 'asc' | 'desc';

	const siteName = 'India Vehicle Stats';
	const filterKeys = ['state', 'rto', 'year', 'month', 'metric', 'category', 'q'];
	const accent = '#3d9bff';
	const highlight = '#ffffff';
	const pageSize = 25;
	const rankedEntries = 10;
	const compareSeedSize = 5;
	const compareLabels: Record<CompareBy, string> = {
		state: 'State',
		rto: 'RTO',
		year: 'Year',
		month: 'Month'
	};
	const currentYear = new Date().getFullYear();

	let manifest = $state.raw<Manifest>();
	let result = $state.raw<QueryResult>();
	let loading = $state(true),
		error = $state(''),
		ready = $state(false);
	let copied = $state(false),
		shareFallback = $state('');
	let tablePage = $state(0);
	let worker: Worker;
	let request = 0;
	const p = $derived(page.url.searchParams);
	const search = $derived(p.get('q') || '');
	const sortSetting = $derived.by<[SortColumn, SortDirection] | undefined>(() => {
		const [column, direction] = (p.get('sort') || '').split('-');
		return ['name', 'value', 'share'].includes(column) && ['asc', 'desc'].includes(direction)
			? [column as SortColumn, direction as SortDirection]
			: undefined;
	});
	const active = $derived(page.params.view || '');
	const unique = <T,>(items: T[]) => [...new Set(items)];
	const filters = $derived.by<Filters>(() => {
		const years = unique(p.getAll('year').map(Number)).filter(Number.isInteger);
		const selectedStates = unique(p.getAll('state').filter(Boolean));
		const rtos = unique(
			p
				.getAll('rto')
				.map((rto) =>
					rto.includes(':') || selectedStates.length !== 1 ? rto : officeKey(selectedStates[0], rto)
				)
		).filter(
			(key) =>
				/^[A-Z]{2}:\d+$/.test(key) &&
				(!selectedStates.length || selectedStates.includes(key.split(':')[0]))
		);
		return {
			years: years.length ? years.sort((a, b) => b - a) : [currentYear],
			months: unique(p.getAll('month').map(Number))
				.filter((m) => Number.isInteger(m) && m >= 1 && m <= 12)
				.sort((a, b) => a - b),
			states: selectedStates,
			rtos,
			metric: p.get('metric') || defaultMetric,
			values: unique(p.getAll('category').filter(Boolean))
		};
	});
	const kind = $derived(dimension(filters.metric));
	const navigation = $derived<{ path: string; label: string; group: Group }[]>([
		{ path: '', label: 'State', group: 'State' },
		{ path: 'rto', label: 'RTO', group: 'RTO' },
		{ path: 'month', label: 'Month', group: 'Month' },
		{ path: 'category', label: kind.singular, group: 'Name' },
		{ path: 'compare', label: 'Compare', group: 'Compare' }
	]);
	const currentNav = $derived(navigation.find((n) => n.path === active) || navigation[0]);
	const group = $derived(currentNav.group);
	/** The geography chart follows the view; elsewhere it narrows to RTOs once a region is picked. */
	const regionGroup = $derived<Group>(
		active === ''
			? 'State'
			: active === 'rto' || filters.states.length || filters.rtos.length
				? 'RTO'
				: 'State'
	);
	const tableChart = $derived<ChartId>(
		group === 'Month' ? 'month' : group === 'Name' ? 'category' : 'region'
	);
	const comparing = $derived(active === 'compare');
	const compareBy = $derived.by<CompareBy>(() => {
		const by = p.get('by') as CompareBy;
		return compareModes.includes(by) ? by : 'month';
	});
	const showShare = $derived(p.get('show') === 'share');
	/** States and RTOs have no sensible "all" to compare, so an empty selection waits for a pick. */
	const compareReady = $derived(
		comparing &&
			!(compareBy === 'state' && !filters.states.length) &&
			!(compareBy === 'rto' && !filters.rtos.length)
	);
	/** Entering Compare picks the filter that already holds several values, else months. */
	const suggestedBy = $derived<CompareBy>(
		filters.rtos.length > 1
			? 'rto'
			: filters.states.length > 1
				? 'state'
				: filters.years.length > 1
					? 'year'
					: 'month'
	);
	const queryKey = $derived(JSON.stringify([filters, compareReady && compareBy]));
	const labels = $derived(officeLabels(manifest?.rtos || []));
	const stateOptions = $derived(
		[...new Set(manifest?.rtos.map((r) => r.state) || [])].sort((a, b) =>
			(states[a] || a).localeCompare(states[b] || b)
		)
	);
	const offices = $derived(
		[...labels]
			.filter(([key]) => !filters.states.length || filters.states.includes(key.split(':')[0]))
			.map(([key, label]) => ({ key, label }))
	);
	const region = $derived(
		filters.rtos.length === 1
			? labels.get(filters.rtos[0]) || filters.rtos[0]
			: filters.rtos.length
				? `${filters.rtos.length} RTOs`
				: filters.states.length === 1
					? states[filters.states[0]] || filters.states[0]
					: filters.states.length
						? `${filters.states.length} states`
						: 'All India'
	);
	const isRevenue = $derived(filters.metric.startsWith('Revenue'));
	const ytd = $derived(filters.metric.includes('(YTD)'));
	const multiYear = $derived(filters.years.length > 1);
	const period = $derived(
		`${filters.months.map((m) => months[m - 1]).join(', ')}${filters.months.length ? ' ' : ''}${[...filters.years].reverse().join(', ')}`
	);
	function entries(of: Group): Entry[] {
		if (!result) return [];
		return of === 'State'
			? result.byState
			: of === 'RTO'
				? result.byOffice
				: of === 'Month'
					? result.trend
					: result.byName;
	}
	const groupLabel = (of: Group) =>
		of === 'Name' ? kind.singular : of === 'RTO' ? 'RTO' : of === 'Month' ? 'Month' : 'State';
	const sorted = $derived.by(() => {
		const query = search.toLowerCase();
		const rows = entries(group).filter((r) => `${r.label} ${r.key}`.toLowerCase().includes(query));
		if (!sortSetting) return rows.sort((a, b) => b.value - a.value);
		const [column, direction] = sortSetting;
		const sign = direction === 'asc' ? 1 : -1;
		const name = (r: Entry) => (group === 'Month' ? r.key : r.label);
		return rows.sort((a, b) =>
			column === 'name' ? sign * name(a).localeCompare(name(b)) : sign * (a.value - b.value)
		);
	});
	const tableRows = $derived(sorted.slice(tablePage * pageSize, tablePage * pageSize + pageSize));
	const trendData = $derived(result?.trend || []);
	const trendDomain = $derived(
		[...filters.years]
			.sort((a, b) => a - b)
			.flatMap((year) => months.map((_, i) => `${year}-${String(i + 1).padStart(2, '0')}`))
	);
	function trendTick(key: string) {
		const [year, month] = key.split('-').map(Number);
		if (!multiYear) return months[month - 1];
		if (month === 1) return String(year);
		return filters.years.length <= 2 && month % 3 === 1 ? months[month - 1] : '';
	}
	function ranked(of: Group) {
		return [...entries(of)]
			.sort((a, b) => b.value - a.value)
			.slice(0, rankedEntries)
			.map((r) => ({ ...r, short: r.label.length > 22 ? r.label.slice(0, 21) + '…' : r.label }));
	}
	const rankCharts = $derived({
		region: {
			id: 'region' as const,
			group: regionGroup,
			heading: regionGroup === 'State' ? 'States' : 'RTOs',
			top: ranked(regionGroup)
		},
		category: {
			id: 'category' as const,
			group: 'Name' as Group,
			heading: kind.plural,
			top: ranked('Name')
		}
	});
	const unit = $derived(
		isRevenue
			? 'revenue'
			: filters.metric.startsWith('Registration')
				? 'registrations'
				: filters.metric.startsWith('Permit')
					? 'permits'
					: 'transactions'
	);
	const unitTitle = $derived(
		(isRevenue ? 'Revenue (₹)' : unit[0].toUpperCase() + unit.slice(1)) + (ytd ? ' (YTD)' : '')
	);
	const sharesMeaningful = $derived(!(ytd && group === 'Month'));
	const percent = (v: number) => (result?.total ? ((v / result.total) * 100).toFixed(1) : '0.0');
	const fmt = (v: number) => `${isRevenue ? '₹' : ''}${compact(v)}`;
	const exact = (v: number) => `${isRevenue ? '₹' : ''}${number(v)}`;

	function byFrequency(options: Option[], frequency: (value: string) => number) {
		if (options.length <= 25) return options;
		return options
			.map((option) => ({ ...option, frequency: frequency(option.value) }))
			.sort((a, b) => b.frequency - a.frequency)
			.map(({ frequency, ...option }) => ({
				...option,
				detail: frequency ? compact(frequency) : option.detail
			}));
	}
	const frequency = $derived(manifest?.frequency);
	const stateFilterOptions = $derived<Option[]>([
		{ value: '', label: 'All India' },
		...byFrequency(
			stateOptions.map((s) => ({ value: s, label: `${states[s] || s} (${s})` })),
			(s) => frequency?.states[s] ?? 0
		)
	]);
	const rtoOptions = $derived<Option[]>([
		{ value: '', label: 'All RTOs' },
		...byFrequency(
			offices.map(({ key, label }) => ({
				value: key,
				label,
				keywords: `${key.replace(':', '')} ${states[key.split(':')[0]] ?? ''}`
			})),
			(key) => frequency?.rtos[key] ?? 0
		)
	]);
	const yearOptions = $derived<Option[]>(
		unique([...filters.years, ...(manifest?.years || [])])
			.sort((a, b) => b - a)
			.map((y) => ({ value: String(y), label: String(y) }))
	);
	const monthOptions: Option[] = [
		{ value: '', label: 'Full year' },
		...months.map((m, i) => ({ value: String(i + 1), label: m }))
	];
	const metricOptions = $derived<Option[]>(
		(manifest?.metrics || [defaultMetric]).map((m) => ({ value: m, label: m }))
	);
	const categoryOptions = $derived.by<Option[]>(() => {
		const names: Entry[] =
			result?.names || filters.values.map((v) => ({ key: v, label: v, value: 0 }));
		const options = names.map((n) => ({
			value: n.key,
			label: n.label,
			detail: n.value ? fmt(n.value) : undefined
		}));
		return [
			{ value: '', label: `All ${kind.plural.toLowerCase()}` },
			...(options.length > 25 ? options : options.sort((a, b) => a.label.localeCompare(b.label)))
		];
	});
	const hasCustomFilters = $derived(
		!!(
			filters.states.length ||
			filters.rtos.length ||
			filters.months.length ||
			filters.values.length ||
			search ||
			filters.metric !== defaultMetric ||
			filters.years.join() !== String(currentYear)
		)
	);

	let hovered = $state<{ chart: ChartId; key: string }>();
	let pointer = $state<{ chart: ChartId; x: number; y: number; width: number }>();
	let tipWidth = $state(0);
	const tipLeft = $derived(
		!pointer
			? 0
			: pointer.x + 14 + tipWidth <= pointer.width
				? pointer.x + 14
				: Math.max(0, pointer.x - 14 - tipWidth)
	);
	const hoveredIn = (chart: ChartId) => (hovered?.chart === chart ? hovered.key : undefined);
	function setHover(chart: ChartId, key: string | undefined) {
		if (key) hovered = { chart, key };
		else if (hovered?.chart === chart) hovered = undefined;
	}
	const activeTrend = $derived(trendData.filter((d) => d.key === hoveredIn('month')));
	function track(chart: ChartId, event: PointerEvent) {
		const box = (event.currentTarget as HTMLElement).getBoundingClientRect();
		pointer = { chart, x: event.clientX - box.left, y: event.clientY - box.top, width: box.width };
	}
	const isTouch = (event: Event) =>
		'pointerType' in event && event.pointerType !== '' && event.pointerType !== 'mouse';
	/**
	 * Touch taps send no pointermove, so replay one to let the chart pick the tapped bar. Touch then
	 * acts on pointerup: the browser fires pointerleave (clearing the hover) before click.
	 */
	function selectUnderFinger(event: PointerEvent) {
		if (event.pointerType === 'mouse') return;
		event.target?.dispatchEvent(
			new PointerEvent('pointermove', {
				bubbles: true,
				clientX: event.clientX,
				clientY: event.clientY,
				pointerType: event.pointerType
			})
		);
	}

	type Changes = Record<string, string | number | string[]>;
	function href(view: string, changes: Changes = {}) {
		const query = new SvelteURLSearchParams(page.url.searchParams.toString());
		if (!('q' in changes)) query.delete('q');
		if (view !== 'compare') for (const key of ['by', 'show', 'region', 'rows']) query.delete(key);
		for (const [key, value] of Object.entries(changes)) {
			query.delete(key);
			for (const item of Array.isArray(value) ? value : [value])
				if (item !== '' && item !== 0) query.append(key, String(item));
		}
		return `${base}/${view}${query.size ? '?' + query.toString() : ''}`;
	}
	function go(view: string, changes: Changes = {}) {
		tablePage = 0;
		const typing = Object.keys(changes).join() === 'q';
		void goto(href(view, changes), { reset: false, replace: typing });
	}
	const update = (changes: Changes) => go(active, changes);
	const withoutFilters = (view: string) =>
		href(view, Object.fromEntries(filterKeys.map((key) => [key, ''])));
	const navigate = (path: string) =>
		path === active
			? withoutFilters(path)
			: path === 'compare'
				? href(path, { by: suggestedBy, ...seedChanges(suggestedBy) })
				: href(path);
	function clearFilters() {
		tablePage = 0;
		void goto(withoutFilters(active), { reset: false });
	}
	/** Text sorts A→Z first, numbers largest first; a third click returns to the default order. */
	function nextSort(column: SortColumn) {
		const first: SortDirection = column === 'name' ? 'asc' : 'desc';
		const second: SortDirection = first === 'asc' ? 'desc' : 'asc';
		if (sortSetting?.[0] !== column) return `${column}-${first}`;
		return sortSetting[1] === first ? `${column}-${second}` : '';
	}
	const sortMark = (column: SortColumn) =>
		sortSetting?.[0] === column ? (sortSetting[1] === 'asc' ? '↑' : '↓') : '';
	const ariaSort = (column: SortColumn) =>
		sortSetting?.[0] === column
			? sortSetting[1] === 'asc'
				? 'ascending'
				: 'descending'
			: undefined;
	async function share() {
		try {
			await navigator.clipboard.writeText(location.href);
			copied = true;
			setTimeout(() => (copied = false), 2200);
		} catch {
			shareFallback = location.href;
		}
	}
	function periodFilter(key: string) {
		const [year, month] = key.split('-');
		return { year, month: String(Number(month)) };
	}
	function drill(of: Group, key: string) {
		if (of === 'State') go('rto', { state: key, rto: '' });
		else if (of === 'RTO') go('category', { rto: key });
		else if (of === 'Month') go('category', periodFilter(key));
		else update({ category: key });
	}
	function pick(chart: ChartId) {
		const key = hoveredIn(chart);
		if (!key) return;
		if (chart === 'month') update(periodFilter(key));
		else drill(rankCharts[chart].group, key);
	}
	const rankedStates = $derived(
		[...stateOptions].sort((a, b) => (frequency?.states[b] ?? 0) - (frequency?.states[a] ?? 0))
	);
	const rankedOffices = $derived(
		offices.map((o) => o.key).sort((a, b) => (frequency?.rtos[b] ?? 0) - (frequency?.rtos[a] ?? 0))
	);
	const rankedAllOffices = $derived(
		[...labels.keys()].sort((a, b) => (frequency?.rtos[b] ?? 0) - (frequency?.rtos[a] ?? 0))
	);
	/**
	 * The last `count` complete months, leaving out the current, partly reported one. Months and
	 * years are separate filters, so a span across New Year also picks those months in both years.
	 */
	function pastMonths(count = 5): Changes {
		const today = new Date();
		const periods = Array.from(
			{ length: count },
			(_, i) => new Date(today.getFullYear(), today.getMonth() - count + i, 1)
		);
		return {
			year: unique(periods.map((d) => String(d.getFullYear()))),
			month: unique(periods.map((d) => String(d.getMonth() + 1)))
		};
	}
	/**
	 * Switching what is compared starts over: every filter but the metric resets, then the new mode
	 * gets the largest states or RTOs, or the current and previous year.
	 */
	function switchCompare(mode: CompareBy) {
		const previousYear = manifest?.years.filter((y) => y < currentYear).sort((a, b) => b - a)[0];
		const fresh: Record<CompareBy, Changes> = {
			state: { state: rankedStates.slice(0, compareSeedSize) },
			rto: { rto: rankedAllOffices.slice(0, compareSeedSize) },
			year: previousYear ? { year: [currentYear, previousYear].map(String) } : {},
			month: pastMonths()
		};
		update({
			by: mode,
			state: '',
			rto: '',
			year: '',
			month: '',
			category: '',
			q: '',
			sort: '',
			region: '',
			rows: '',
			...fresh[mode]
		});
	}
	/**
	 * Fills a selection of fewer than two values with the largest states or RTOs, or the previous
	 * year. Comparing states drops the RTO filter, which would otherwise empty states without them.
	 */
	function seedChanges(by: CompareBy): Changes {
		const topUp = (selected: string[], ranked: string[]) =>
			unique([...selected, ...ranked]).slice(0, Math.max(compareSeedSize, selected.length));
		if (by === 'state')
			return {
				...(filters.states.length < 2 && { state: topUp(filters.states, rankedStates) }),
				rto: ''
			};
		if (by === 'rto' && filters.rtos.length < 2) return { rto: topUp(filters.rtos, rankedOffices) };
		if (by === 'month' && filters.months.length < 2) return pastMonths();
		if (by === 'year' && filters.years.length < 2) {
			const previous = manifest?.years.filter((y) => y < filters.years[0]).sort((a, b) => b - a)[0];
			if (previous) return { year: [filters.years[0], previous].map(String) };
		}
		return {};
	}
	const compareSeed = $derived(
		(compareBy === 'state' && rankedStates.length) || (compareBy === 'rto' && rankedOffices.length)
			? {
					label: `Compare the ${compareSeedSize} largest ${compareBy === 'state' ? 'states' : 'RTOs'}`,
					run: () => update(seedChanges(compareBy))
				}
			: undefined
	);
	const comparedFilter = (by: CompareBy) => (comparing && compareBy === by ? 'compared' : '');
	const comparedCount = $derived(result?.series?.length ?? 0);
	const comparedNoun = $derived(
		comparedCount === 1
			? { state: 'state', rto: 'RTO', year: 'year', month: 'month' }[compareBy]
			: { state: 'states', rto: 'RTOs', year: 'years', month: 'months' }[compareBy]
	);

	function exportCsv() {
		const escape = (s: string) => '"' + s.replaceAll('"', '""') + '"';
		const csv = [
			`${escape(groupLabel(group))},${unitTitle},Share (%)`,
			...sorted.map(
				(r) => `${escape(r.label)},${r.value},${sharesMeaningful ? percent(r.value) : ''}`
			)
		].join('\r\n');
		const url = URL.createObjectURL(new Blob(['﻿' + csv], { type: 'text/csv;charset=utf-8' }));
		const a = document.createElement('a');
		a.href = url;
		a.download = `india-vehicle-stats-${filters.years.join('-')}-${groupLabel(group).toLowerCase().replaceAll(' ', '-')}.csv`;
		a.click();
		URL.revokeObjectURL(url);
	}
	function runQuery() {
		if (!manifest || !worker) return;
		loading = true;
		error = '';
		result = undefined;
		worker.postMessage({
			id: ++request,
			filters,
			compare: compareReady ? compareBy : undefined,
			manifest,
			base: base + '/'
		});
	}
	onMount(() => {
		worker = new Worker(new URL('../query.worker.ts', import.meta.url), { type: 'module' });
		worker.onmessage = ({
			data
		}: MessageEvent<{ id: number; error?: string; result?: QueryResult }>) => {
			if (data.id !== request) return;
			loading = false;
			error = data.error || '';
			result = data.result;
		};
		worker.onerror = () => {
			loading = false;
			error = 'The query worker could not start. Reload to try again.';
		};
		const controller = new AbortController();
		fetch(`${base}/data/manifest.json`, { signal: controller.signal })
			.then((r) => {
				if (!r.ok)
					throw new Error('The data catalog is unavailable. Reload the page or try again later.');
				return r.json();
			})
			.then((data: Manifest) => {
				manifest = data;
				ready = true;
			})
			.catch((e: unknown) => {
				if (!(e instanceof Error && e.name === 'AbortError')) {
					error = e instanceof Error ? e.message : String(e);
					loading = false;
				}
			});
		return () => {
			controller.abort();
			worker.terminate();
		};
	});
	$effect(() => {
		if (ready && manifest) {
			void queryKey;
			untrack(runQuery);
		}
	});
	$effect(() => {
		void search;
		void sortSetting;
		void group;
		tablePage = 0;
	});
</script>

{#snippet tooltip(title: string, value: number)}
	<div
		class="tooltip"
		bind:offsetWidth={tipWidth}
		style:left="{tipLeft}px"
		style:top="{pointer?.y ?? 0}px"
	>
		<span>{title}</span>
		<strong>{fmt(value)}<small>{unit}</small></strong>
		<small>Click to drill down</small>
	</div>
{/snippet}

{#snippet loader()}
	<div class="chart-empty"><span class="loader" aria-label="Loading data"></span></div>
{/snippet}

{#snippet sortButton(column: SortColumn, label: string)}
	<button class="sort-button" onclick={() => update({ sort: nextSort(column), q: search })}>
		{label}<span class="sort-mark" aria-hidden="true">{sortMark(column)}</span>
	</button>
{/snippet}

{#snippet rankChart(chart: (typeof rankCharts)['region' | 'category'])}
	{@const lit = chart.top.filter((r) => r.key === hoveredIn(chart.id))}
	<section aria-label={chart.heading}>
		<h2>{chart.heading}</h2>
		<div
			class="chart"
			class:interactive={lit.length}
			role="presentation"
			aria-label={`Top ${chart.heading.toLowerCase()} by ${unit}`}
			onpointerdown={selectUnderFinger}
			onpointermove={(e) => track(chart.id, e)}
			onpointerleave={() => (pointer = undefined)}
			onpointerup={(e) => isTouch(e) && pick(chart.id)}
			onclick={(e) => !isTouch(e) && pick(chart.id)}
		>
			{#if loading}{@render loader()}{:else if chart.top.length}
				<Plot
					height={Math.min(300, 60 + chart.top.length * 26)}
					marginLeft={180}
					marginRight={24}
					marginBottom={30}
					x={{
						grid: true,
						ticks: axisTicks(chart.top[0]?.value ?? 0),
						tickFormat: (v) => compact(Number(v)),
						label: false
					}}
					y={{
						domain: chart.top.map((r) => r.key).reverse(),
						tickFormat: (v) =>
							chart.top.find((r) => r.key === (typeof v === 'string' ? v : ''))?.short ||
							(typeof v === 'string' ? v : ''),
						label: false
					}}
				>
					<BarX data={chart.top} x="value" y="key" fill={accent} />
					<BarX data={lit} x="value" y="key" fill={highlight} />
					<Pointer
						data={chart.top}
						y="key"
						maxDistance={1000}
						onupdate={(rows: typeof chart.top) => setHover(chart.id, rows[0]?.key)}
					/>
				</Plot>
				{#if pointer?.chart === chart.id && lit[0]}
					{@render tooltip(lit[0].label, lit[0].value)}
				{/if}
			{:else}<div class="chart-empty">No data</div>{/if}
		</div>
	</section>
{/snippet}

<svelte:head>
	<title>{currentNav.label} · {siteName}</title>
	<meta
		name="description"
		content="India vehicle registrations, permits, revenue and transactions by region, time and category."
	/>
	<meta name="theme-color" content="#000000" />
</svelte:head>

<main data-query-state={loading ? 'loading' : error ? 'error' : 'ready'} aria-busy={loading}>
	<div class="view-tools">
		<nav aria-label="Views">
			{#each navigation as item (item.path)}
				<a
					href={navigate(item.path)}
					class:active={active === item.path}
					aria-current={active === item.path ? 'page' : undefined}
				>
					{item.label}
				</a>
			{/each}
		</nav>
		<div class="actions">
			{#if hasCustomFilters}
				<button onclick={clearFilters} aria-label="Clear filters" title="Clear filters">
					<Icon name="filter-x" />
				</button>
			{/if}
			<button
				onclick={share}
				aria-label={copied ? 'Link copied' : 'Copy link to this view'}
				title={copied ? 'Link copied' : 'Copy link to this view'}
				class:copied
			>
				<Icon name={copied ? 'check' : 'share'} />
			</button>
		</div>
	</div>

	<section class="filters" aria-label="Filters">
		<fieldset>
			<legend>Region</legend>
			<div class="filter-pair">
				<Combobox
					label="State"
					class={comparedFilter('state')}
					multiple
					options={stateFilterOptions}
					value={filters.states}
					onselect={(state: string[]) =>
						update({
							state,
							rto: filters.rtos.filter((key) => !state.length || state.includes(key.split(':')[0]))
						})}
				/>
				<Combobox
					label="RTO"
					class={comparedFilter('rto')}
					multiple
					options={rtoOptions}
					value={filters.rtos}
					onselect={(rto: string[]) => update({ rto })}
				/>
			</div>
		</fieldset>
		<fieldset>
			<legend>Time</legend>
			<div class="filter-pair">
				<Combobox
					label="Year"
					class={comparedFilter('year')}
					multiple
					options={yearOptions}
					value={filters.years.map(String)}
					onselect={(year: string[]) => update({ year })}
				/>
				<Combobox
					label="Month"
					class={comparedFilter('month')}
					multiple
					options={monthOptions}
					value={filters.months.map(String)}
					onselect={(month: string[]) => update({ month })}
				/>
			</div>
		</fieldset>
		<fieldset>
			<legend>Category</legend>
			<div class="filter-pair">
				<Combobox
					label="Metric"
					options={metricOptions}
					value={[filters.metric]}
					onselect={([metric]: string[]) => update({ metric: metric ?? '', category: '' })}
				/>
				<Combobox
					label={kind.singular}
					multiple
					options={categoryOptions}
					value={filters.values}
					onselect={(category: string[]) => update({ category })}
				/>
			</div>
		</fieldset>
		{#if comparing}
			<fieldset class="compare-controls">
				<legend>Compare</legend>
				<div class="compare-row">
					<div class="segmented" role="group" aria-label="Compare by">
						{#each compareModes as mode (mode)}
							<button
								aria-pressed={compareBy === mode}
								onclick={() => compareBy !== mode && switchCompare(mode)}
							>
								{compareLabels[mode]}
							</button>
						{/each}
					</div>
					<div class="segmented" role="group" aria-label="Values or shares">
						<button aria-pressed={!showShare} onclick={() => update({ show: '' })}>Values</button>
						<button
							aria-pressed={showShare}
							onclick={() => update({ show: 'share' })}
							title="Each value as a share of its column's total"
						>
							Share
						</button>
					</div>
				</div>
			</fieldset>
		{/if}
	</section>

	{#if shareFallback}<div class="notice">
			<label>
				Permalink<input readonly value={shareFallback} onfocus={(e) => e.currentTarget.select()} />
			</label><button onclick={() => (shareFallback = '')} aria-label="Close permalink">
				<Icon name="close" size={15} />
			</button>
		</div>{/if}
	{#if error}<div class="notice error" role="alert">
			<span>{error}</span><button onclick={runQuery}>Retry</button>
		</div>{/if}

	<section class="summary" aria-label="Key figures">
		{#if loading}
			<p><strong>—</strong></p>
		{:else if comparing}
			{#if comparedCount}<p>Comparing <strong>{comparedCount}</strong> {comparedNoun}</p>{/if}
		{:else if result?.observations}
			<p>
				<strong class="total" data-testid="total" title={number(result.total)}>
					{fmt(result.total)}
				</strong>
				{unit}{ytd ? ' (YTD)' : ''} across <strong>{compact(result.offices)}</strong>
				{result.offices === 1 ? 'RTO' : 'RTOs'} in <strong>{result.reportedMonths}</strong>
				{result.reportedMonths === 1 ? 'month' : 'months'}
			</p>
		{:else}
			<p><strong data-testid="total">N/A</strong> {unit}</p>
		{/if}
	</section>
	{#if !loading && result && !result.observations}<p class="note">
			No data for this selection.
		</p>{/if}
	{#if ytd}<p class="note">
			YTD: latest snapshot per office; monthly values are cumulative{filters.months.length > 1
				? `, so the total uses ${months[Math.max(...filters.months) - 1]}`
				: ''}.
		</p>{/if}

	{#if comparing}
		<Compare
			{result}
			{loading}
			by={compareBy}
			share={showShare}
			{filters}
			{kind}
			{unit}
			{isRevenue}
			{search}
			sort={p.get('sort') || ''}
			{update}
			seed={compareSeed}
			regionParam={p.get('region') || ''}
			rowsParam={p.get('rows') || ''}
		/>
	{:else}
		<div class="content">
			<div class="charts">
				{@render rankChart(rankCharts.region)}
				<section aria-label="Months">
					<h2>Months</h2>
					<div
						class="chart"
						class:interactive={activeTrend.length}
						role="presentation"
						aria-label={`Monthly ${unit} for ${region}, ${period}`}
						onpointerdown={selectUnderFinger}
						onpointermove={(e) => track('month', e)}
						onpointerleave={() => (pointer = undefined)}
						onpointerup={(e) => isTouch(e) && pick('month')}
						onclick={(e) => !isTouch(e) && pick('month')}
					>
						{#if loading}{@render loader()}{:else if trendData.length}
							<Plot
								height={240}
								marginLeft={64}
								marginRight={12}
								marginBottom={35}
								y={{
									grid: true,
									zero: true,
									ticks: axisTicks(Math.max(...trendData.map((d) => d.value))),
									tickFormat: (v) => compact(Number(v)),
									label: false
								}}
								x={{
									domain: trendDomain,
									tickFormat: (v) => trendTick(typeof v === 'string' ? v : ''),
									label: false
								}}
							>
								<RuleY data={[0]} stroke="var(--line)" />
								<BarY
									data={trendData}
									x="key"
									y="value"
									fill={accent}
									inset={multiYear ? 0.5 : 2}
								/>
								<BarY
									data={activeTrend}
									x="key"
									y="value"
									fill={highlight}
									inset={multiYear ? 0.5 : 2}
								/>
								<Pointer
									data={trendData}
									x="key"
									maxDistance={1000}
									onupdate={(rows: typeof trendData) => setHover('month', rows[0]?.key)}
								/>
							</Plot>
							{#if pointer?.chart === 'month' && activeTrend[0]}
								{@render tooltip(
									multiYear ? activeTrend[0].label : `${activeTrend[0].label} ${filters.years[0]}`,
									activeTrend[0].value
								)}
							{/if}
						{:else}<div class="chart-empty">No monthly data</div>{/if}
					</div>
				</section>
				{@render rankChart(rankCharts.category)}
			</div>

			<section class="data-table" aria-label="Data table">
				<div class="table-scroll">
					<table>
						<thead>
							<tr>
								<th aria-sort={ariaSort('name')}>
									<div class="name-header">
										{@render sortButton('name', groupLabel(group))}
										<label class="search-field">
											<Icon name="search" size={13} />
											<input
												aria-label="Search table"
												placeholder="Filter…"
												value={search}
												oninput={(e) => update({ q: e.currentTarget.value })}
											/>
										</label>
									</div>
								</th><th class="numeric" aria-sort={ariaSort('value')}>
									{@render sortButton('value', unitTitle)}
								</th><th class="numeric" aria-sort={ariaSort('share')}>
									{@render sortButton('share', 'Share')}
								</th>
							</tr>
						</thead>
						<tbody>
							{#if loading}<tr>
									<td colspan="3" class="table-message">Loading…</td>
								</tr>{:else if !tableRows.length}<tr>
									<td colspan="3" class="table-message">{search ? 'No matches' : 'No data'}</td>
								</tr>
							{:else}{#each tableRows as row (row.key)}<tr
										class:highlighted={row.key === hoveredIn(tableChart)}
										onpointerenter={() => setHover(tableChart, row.key)}
										onpointerleave={() => setHover(tableChart, undefined)}
									>
										<td>
											<button class="row-link" onclick={() => drill(group, row.key)}>
												{row.label}
											</button>
										</td><td class="numeric" title={exact(row.value)}>
											{fmt(row.value)}
										</td><td class="numeric muted">
											{sharesMeaningful ? percent(row.value) + '%' : '—'}
										</td>
									</tr>{/each}{/if}
						</tbody>
					</table>
				</div>
				<div class="table-bottom">
					{#if sorted.length > pageSize}
						<span>
							{tablePage * pageSize + 1}–{Math.min((tablePage + 1) * pageSize, sorted.length)} / {compact(
								sorted.length
							)}
						</span>
						<div class="pagination">
							<button
								disabled={tablePage === 0}
								onclick={() => tablePage--}
								aria-label="Previous page"
							>
								←
							</button><button
								disabled={(tablePage + 1) * pageSize >= sorted.length}
								onclick={() => tablePage++}
								aria-label="Next page"
							>
								→
							</button>
						</div>
					{/if}
					<button
						class="export-button"
						onclick={exportCsv}
						disabled={loading || !sorted.length}
						aria-label="Export CSV"
						title="Export CSV"
					>
						<Icon name="download" size={16} /><span>CSV</span>
					</button>
				</div>
			</section>
		</div>
	{/if}
</main>
