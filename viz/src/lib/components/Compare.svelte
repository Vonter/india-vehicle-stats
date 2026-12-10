<script lang="ts">
	import { Plot, Line, Dot, RuleX, RuleY, Pointer } from 'svelteplot';
	import Icon from './Icon.svelte';
	import {
		months,
		compact,
		axisTicks,
		number,
		type CompareBy,
		type Entry,
		type Filters,
		type QueryResult,
		type Series
	} from '../data';

	type Changes = Record<string, string | number | string[]>;
	type Trace = { key: string; label: string; color: string; points: Point[] };
	type Point = { x: string; y: number; line: string };
	type Row = { key: string; label: string; values: (number | undefined)[]; combined: number };

	let {
		result,
		loading,
		by,
		share,
		filters,
		kind,
		unit,
		isRevenue,
		search,
		sort,
		update,
		seed,
		regionParam,
		rowsParam
	}: {
		result: QueryResult | undefined;
		loading: boolean;
		by: CompareBy;
		/** Show each value as a share of its series total instead of the raw figure. */
		share: boolean;
		filters: Filters;
		kind: { singular: string; plural: string };
		unit: string;
		isRevenue: boolean;
		search: string;
		sort: string;
		update: (changes: Changes) => void;
		/** Fills an empty State or RTO selection with the largest ones. */
		seed: { label: string; run: () => void } | undefined;
		/** `state` or `rto` from the URL; empty picks RTOs once a single state or any RTO is selected. */
		regionParam: string;
		/** What the table's rows list: `state`, `rto` or `month`; empty means the metric's categories. */
		rowsParam: string;
	} = $props();

	/** Validated for colour-blind separation against the black surface; slot 1 is the site accent. */
	const palette = [
		'#3d9bff',
		'#e76624',
		'#00a888',
		'#d28e05',
		'#e24d8b',
		'#0aac23',
		'#9887ef',
		'#eb6263'
	];
	const colorAt = (i: number) => palette[i % palette.length];
	const pageSize = 25;
	const rankedCategories = 10;
	const rankedRegions = 10;

	const nouns: Record<CompareBy, [singular: string, plural: string, filter: string]> = {
		state: ['state', 'states', 'Region'],
		rto: ['RTO', 'RTOs', 'Region'],
		year: ['year', 'years', 'Time'],
		month: ['month', 'months', 'Time']
	};
	const [singular, plural, filterGroup] = $derived(nouns[by]);

	const series = $derived<Series[]>(result?.series ?? []);
	const needsSelection = $derived(
		(by === 'state' && !filters.states.length) || (by === 'rto' && !filters.rtos.length)
	);
	const multiYear = $derived(filters.years.length > 1);
	const lineLimit = palette.length;

	const shareOf = (value: number, total: number) => (total ? value / total : 0);
	const shown = (value: number, seriesIndex: number) =>
		share ? shareOf(value, series[seriesIndex]?.total ?? 0) : value;
	const money = (v: string) => `${isRevenue ? '₹' : ''}${v}`;
	const percent = (v: number) => `${(v * 100).toFixed(1)}%`;
	const fmt = (v: number) => (share ? percent(v) : money(compact(v)));
	const fmtValue = (v: number) => money(compact(v));
	const exact = (v: number) => money(number(v));

	/** One row per key, with each series' value (if any), largest combined figure first. */
	function tabulate(pick: (s: Series) => Entry[]): Row[] {
		const lookups = series.map((s) => new Map(pick(s).map((e) => [e.key, e.value])));
		const labels = new Map(series.flatMap((s) => pick(s).map((e) => [e.key, e.label] as const)));
		return [...labels]
			.map(([key, label]) => {
				const values = lookups.map((lookup) => lookup.get(key));
				return {
					key,
					label,
					values,
					combined: values.reduce<number>((sum, v) => sum + (v ?? 0), 0)
				};
			})
			.sort((a, b) => b.combined - a.combined);
	}
	const byCombined = $derived(tabulate((s) => s.byName));

	type RowKind = 'category' | 'state' | 'rto' | 'month';
	/** The compared variable is already the columns, so it is never offered as rows. */
	const rowChoices: Record<CompareBy, RowKind[]> = {
		state: ['category', 'rto', 'month'],
		rto: ['category', 'month'],
		year: ['category', 'state', 'rto', 'month'],
		month: ['category', 'state', 'rto']
	};
	const rowKind = $derived<RowKind>(
		(rowChoices[by] as string[]).includes(rowsParam) ? (rowsParam as RowKind) : 'category'
	);
	const rowLabels = $derived<Record<RowKind, string>>({
		category: kind.singular,
		state: 'State',
		rto: 'RTO',
		month: 'Month'
	});
	const tableBase = $derived(
		rowKind === 'category'
			? byCombined
			: tabulate((s) =>
					rowKind === 'state' ? s.byState : rowKind === 'rto' ? s.byOffice : s.trend
				)
	);
	/** Clicking a row narrows the comparison to it, where that keeps the compared columns intact. */
	function rowAction(key: string): Changes | undefined {
		if (rowKind === 'category') return { category: key };
		if (rowKind === 'state') return { state: key, rto: '', region: '' };
		if (rowKind === 'rto') return by === 'state' ? undefined : { rto: key, region: '' };
		if (by === 'year') return { month: String(Number(key)) };
		const [year, month] = key.split('-');
		return { year, month: String(Number(month)) };
	}

	const sortSetting = $derived.by(() => {
		const split = sort.lastIndexOf('-');
		const column = sort.slice(0, split);
		const direction = sort.slice(split + 1);
		const valid =
			(column === 'name' || series.some((s) => s.key === column)) &&
			(direction === 'asc' || direction === 'desc');
		return valid ? { column, direction } : undefined;
	});
	const sorted = $derived.by(() => {
		const query = search.toLowerCase();
		const matching = tableBase.filter((r) => r.label.toLowerCase().includes(query));
		if (!sortSetting)
			return rowKind === 'month' ? matching.sort((a, b) => a.key.localeCompare(b.key)) : matching;
		const sign = sortSetting.direction === 'asc' ? 1 : -1;
		if (sortSetting.column === 'name')
			return matching.sort((a, b) => sign * a.label.localeCompare(b.label));
		const index = series.findIndex((s) => s.key === sortSetting.column);
		const cell = (r: Row) => shown(r.values[index] ?? 0, index);
		return matching.sort((a, b) => sign * (cell(a) - cell(b)) || b.combined - a.combined);
	});
	let tablePage = $state(0);
	const tableRows = $derived(sorted.slice(tablePage * pageSize, (tablePage + 1) * pageSize));
	$effect(() => {
		void search;
		void sort;
		void by;
		void share;
		tablePage = 0;
	});
	function nextSort(column: string) {
		const first = column === 'name' ? 'asc' : 'desc';
		const second = first === 'asc' ? 'desc' : 'asc';
		if (sortSetting?.column !== column) return `${column}-${first}`;
		return sortSetting.direction === first ? `${column}-${second}` : '';
	}
	const sortMark = (column: string) =>
		sortSetting?.column === column ? (sortSetting.direction === 'asc' ? '↑' : '↓') : '';
	const ariaSort = (column: string) =>
		sortSetting?.column === column
			? sortSetting.direction === 'asc'
				? 'ascending'
				: 'descending'
			: undefined;

	const monthKey = (m: number) => String(m).padStart(2, '0');
	const selectedMonths = $derived(
		filters.months.length ? filters.months : months.map((_, i) => i + 1)
	);
	/** Each compared state or RTO over time. */
	const lines = $derived<Trace[]>(
		series.slice(0, lineLimit).map((s, i) => ({
			key: s.key,
			label: s.label,
			color: colorAt(i),
			points: s.trend.map((t) => ({ x: t.key, y: t.value, line: s.key }))
		}))
	);
	const xDomain = $derived(
		[...filters.years]
			.sort((a, b) => a - b)
			.flatMap((y) => selectedMonths.map((m) => `${y}-${monthKey(m)}`))
	);
	function xLabel(key: string, long = false) {
		const [year, month] = key.split('-').map(Number);
		return long || multiYear ? `${months[month - 1]} ${year}` : months[month - 1];
	}
	function xTick(key: string) {
		if (!multiYear) return xLabel(key);
		const month = Number(key.split('-')[1]);
		if (month === 1 || key === xDomain[0]) return key.split('-')[0];
		return filters.years.length <= 2 && xDomain.length > 12 && month % 3 === 1
			? months[month - 1]
			: xDomain.length <= 12
				? months[month - 1]
				: '';
	}
	const linePoints = $derived(lines.flatMap((l) => l.points));
	const yMax = $derived(Math.max(0, ...linePoints.map((p) => p.y)));
	const lineTicks = $derived(axisTicks(yMax));

	const regionLevel = $derived<'state' | 'rto'>(
		regionParam === 'state' || regionParam === 'rto'
			? regionParam
			: filters.states.length === 1 || filters.rtos.length
				? 'rto'
				: 'state'
	);
	const topRegions = $derived(
		tabulate((s) => (regionLevel === 'state' ? s.byState : s.byOffice)).slice(0, rankedRegions)
	);
	/** Narrows the comparison to one region; the chart then follows the default level for it. */
	const pickRegion = (key: string) =>
		update(
			regionLevel === 'state' ? { state: key, rto: '', region: '' } : { rto: key, region: '' }
		);

	/** The categories with the largest combined figure, one bar per compared value. */
	const topCategories = $derived(byCombined.slice(0, rankedCategories));
	const charted = $derived(series.slice(0, lineLimit));
	/** The largest displayed value among the given rows, for a shared bar scale. */
	const scaleMax = (rows: Row[], count: number) =>
		Math.max(
			0,
			...rows.flatMap((row) =>
				row.values.slice(0, count).map((v, i) => (v === undefined ? 0 : shown(v, i)))
			)
		);
	const percentOf = (value: number | undefined, i: number, max: number) =>
		value === undefined || !max ? 0 : (shown(value, i) / max) * 100;

	let emphasis = $state<string>();
	const lineOpacity = (key: string) => (emphasis && emphasis !== key ? 0.18 : 1);
	let hoveredX = $state<string>();
	type ChartId = 'line' | 'categories' | 'regions';
	let hovered = $state<{ chart: ChartId; key: string; index?: number }>();
	let pointer = $state<{ chart: ChartId; x: number; y: number; width: number }>();
	let tipWidth = $state(0);
	const tipLeft = $derived(
		!pointer
			? 0
			: pointer.x + 14 + tipWidth <= pointer.width
				? pointer.x + 14
				: Math.max(0, pointer.x - 14 - tipWidth)
	);
	function track(chart: ChartId, event: PointerEvent) {
		const box = (event.currentTarget as HTMLElement).getBoundingClientRect();
		pointer = { chart, x: event.clientX - box.left, y: event.clientY - box.top, width: box.width };
	}
	/** Touch taps send no pointermove; replay one so the chart can find the tapped position. */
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
	const lineReadout = $derived(
		hoveredX === undefined
			? []
			: lines
					.map((l) => ({ ...l, value: l.points.find((p) => p.x === hoveredX)?.y }))
					.filter((l) => l.value !== undefined)
					.sort((a, b) => b.value! - a.value!)
	);
	const readoutFor = (row: Row) =>
		charted
			.flatMap((s, i) => {
				const value = row.values[i];
				return value === undefined
					? []
					: [{ label: s.label, color: colorAt(i), value: shown(value, i) }];
			})
			.sort((a, b) => b.value - a.value);
	/** The RTO filter applies within every compared state, so a state with none of them stays empty. */
	const statesWithoutRtos = $derived(
		by === 'state' && filters.rtos.length
			? series
					.filter((s) => !filters.rtos.some((key) => key.startsWith(s.key + ':')))
					.map((s) => s.label)
			: []
	);

	/** Drawn scrollbars above and below the table: overlay scrollbars stay invisible on macOS and iOS. */
	let scroller = $state<HTMLDivElement>();
	let viewWidth = $state(0);
	let tableWidth = $state(0);
	let scrolled = $state(0);
	const overflowing = $derived(tableWidth > viewWidth + 1);
	const thumbWidth = $derived(overflowing ? (viewWidth / tableWidth) * 100 : 100);
	const thumbLeft = $derived(overflowing ? (scrolled / tableWidth) * 100 : 0);
	function dragScrollbar(event: PointerEvent) {
		if (!scroller || event.button > 0) return;
		const track = event.currentTarget as HTMLElement;
		const box = track.getBoundingClientRect();
		const ratio = tableWidth / box.width;
		const onThumb = (event.target as HTMLElement).classList.contains('scrollbar-thumb');
		if (!onThumb)
			scroller.scrollLeft = (event.clientX - box.left) * ratio - scroller.clientWidth / 2;
		const startX = event.clientX;
		const start = scroller.scrollLeft;
		track.setPointerCapture(event.pointerId);
		const move = (e: PointerEvent) => {
			if (scroller) scroller.scrollLeft = start + (e.clientX - startX) * ratio;
		};
		const stop = () => {
			track.removeEventListener('pointermove', move);
			track.removeEventListener('pointerup', stop);
			track.removeEventListener('pointercancel', stop);
		};
		track.addEventListener('pointermove', move);
		track.addEventListener('pointerup', stop);
		track.addEventListener('pointercancel', stop);
		event.preventDefault();
	}

	function headerParts(label: string) {
		const match = /^(\S+) \((.+)\)$/.exec(label);
		return match ? { main: match[1], detail: match[2] } : { main: label, detail: '' };
	}

	function exportCsv() {
		const escape = (s: string) => '"' + s.replaceAll('"', '""') + '"';
		const csv = [
			[rowLabels[rowKind], ...series.map((s) => s.label + (share ? ' (%)' : ''))]
				.map(escape)
				.join(','),
			...sorted.map((r) =>
				[
					escape(r.label),
					...r.values.map((v, i) =>
						v === undefined ? '' : share ? (shown(v, i) * 100).toFixed(2) : String(v)
					)
				].join(',')
			)
		].join('\r\n');
		const url = URL.createObjectURL(new Blob(['﻿' + csv], { type: 'text/csv;charset=utf-8' }));
		const a = document.createElement('a');
		a.href = url;
		a.download = `india-vehicle-stats-compare-${by}-${filters.years.join('-')}.csv`;
		a.click();
		URL.revokeObjectURL(url);
	}
</script>

{#snippet swatch(color: string, width = 16)}
	<span class="swatch" style:width="{width}px" style:background={color} aria-hidden="true"></span>
{/snippet}

{#snippet scrollbar()}
	{#if overflowing}
		<div class="scrollbar" role="presentation" aria-hidden="true" onpointerdown={dragScrollbar}>
			<div class="scrollbar-track">
				<div class="scrollbar-thumb" style:width="{thumbWidth}%" style:left="{thumbLeft}%"></div>
			</div>
		</div>
	{/if}
{/snippet}

{#snippet loader()}
	<div class="chart-empty"><span class="loader" aria-label="Loading data"></span></div>
{/snippet}

{#snippet legend(items: { key: string; label: string; color: string }[])}
	<ul class="legend" aria-label="Legend">
		{#each items as item (item.key)}
			<li>
				<button
					class:dimmed={emphasis && emphasis !== item.key}
					aria-pressed={emphasis === item.key}
					onpointerenter={(e) => e.pointerType === 'mouse' && (emphasis = item.key)}
					onpointerleave={(e) => e.pointerType === 'mouse' && (emphasis = undefined)}
					onclick={() => (emphasis = emphasis === item.key ? undefined : item.key)}
				>
					{@render swatch(item.color)}<span>{item.label}</span>
				</button>
			</li>
		{/each}
	</ul>
{/snippet}

{#snippet readout(
	title: string,
	items: { label: string; color: string; value: number }[],
	shares: boolean,
	hint = ''
)}
	<div
		class="tooltip readout"
		bind:offsetWidth={tipWidth}
		style:left="{tipLeft}px"
		style:top="{pointer?.y ?? 0}px"
	>
		<span>{title}</span>
		<ol>
			{#each items as item (item.label)}
				<li>
					{@render swatch(item.color, 12)}<span class="readout-label">{item.label}</span>
					<strong>{shares ? percent(item.value) : fmtValue(item.value)}</strong>
				</li>
			{/each}
		</ol>
		{#if hint}<small>{hint}</small>{/if}
	</div>
{/snippet}

{#snippet groupedBars(chart: ChartId, rows: Row[], pick: (key: string) => void)}
	{@const max = scaleMax(rows, charted.length)}
	{@const active = hovered?.chart === chart ? rows.find((r) => r.key === hovered?.key) : undefined}
	<div
		class="chart"
		role="presentation"
		onpointermove={(e) => track(chart, e)}
		onpointerleave={() => {
			pointer = undefined;
			hovered = undefined;
		}}
	>
		<ol class="bar-groups">
			{#each rows as row (row.key)}
				<li>
					<button
						class="bar-group"
						class:active={active?.key === row.key}
						aria-label="Filter to {row.label}"
						onpointerenter={() => (hovered = { chart, key: row.key })}
						onclick={() => pick(row.key)}
					>
						<span class="bar-label">{row.label}</span>
						{#each charted as s, i (s.key)}
							{@const value = row.values[i]}
							{@const width = percentOf(value, i, max)}
							<span class="bar-row" style:opacity={lineOpacity(s.key)}>
								<span
									class="bar"
									class:empty={!width}
									style:width="calc((100% - var(--bar-label-space)) * {width / 100})"
									style:background={colorAt(i)}
								></span>
								<span class="bar-value">{value === undefined ? '—' : fmt(shown(value, i))}</span>
							</span>
						{/each}
					</button>
				</li>
			{/each}
		</ol>
		{#if pointer?.chart === chart && active}
			{@render readout(active.label, readoutFor(active), share, 'Click to filter')}
		{/if}
	</div>
{/snippet}

{#if needsSelection}
	<section class="compare-empty" aria-label="Choose what to compare">
		<h2>Choose the {plural} to compare</h2>
		<p>
			Pick two or more in the {singular === 'state' ? 'State' : 'RTO'} filter above.
		</p>
		{#if seed}<button class="seed-button" onclick={seed.run}>{seed.label}</button>{/if}
	</section>
{:else}
	{#if !loading && series.length === 1}<p class="note compare-note">
			Only one {singular} selected. Add another in the {filterGroup} filter to compare.
		</p>{/if}
	{#if !loading && statesWithoutRtos.length}<p class="note compare-note">
			{statesWithoutRtos.join(', ')}
			{statesWithoutRtos.length === 1 ? 'has' : 'have'} none of the selected RTOs, so
			{statesWithoutRtos.length === 1 ? 'it shows' : 'they show'} no data.
			<button class="note-action" onclick={() => update({ rto: '' })}>Clear the RTO filter</button>
		</p>{/if}
	<div class="content compare">
		<div class="charts">
			{#if by === 'state' || by === 'rto'}
				<section aria-label="Months">
					<h2>Months</h2>
					{#if !loading && lines.length}{@render legend(lines)}{/if}
					<div
						class="chart"
						role="presentation"
						aria-label={`Monthly ${unit} per ${singular}`}
						onpointerdown={selectUnderFinger}
						onpointermove={(e) => track('line', e)}
						onpointerleave={() => {
							pointer = undefined;
							hoveredX = undefined;
						}}
					>
						{#if loading}{@render loader()}{:else if linePoints.length}
							<Plot
								height={280}
								marginLeft={64}
								marginRight={16}
								marginBottom={35}
								y={{
									grid: true,
									zero: true,
									domain: [0, Math.max(yMax, lineTicks.at(-1) ?? 0) || 1],
									ticks: lineTicks,
									tickFormat: (v) => compact(Number(v)),
									label: false
								}}
								x={{
									type: 'point',
									padding: 0.4,
									domain: xDomain,
									tickFormat: (v) => xTick(typeof v === 'string' ? v : ''),
									label: false
								}}
							>
								<RuleY data={[0]} stroke="var(--line)" />
								{#if hoveredX !== undefined}<RuleX
										data={[hoveredX]}
										stroke="var(--muted)"
										strokeOpacity={0.6}
									/>{/if}
								{#each lines as l (l.key)}
									<Line
										data={l.points}
										x="x"
										y="y"
										stroke={l.color}
										strokeWidth={emphasis === l.key ? 3 : 2}
										strokeOpacity={lineOpacity(l.key)}
										strokeLinejoin="round"
									/>
									{#if xDomain.length <= 13 || l.points.length === 1}
										<Dot
											data={l.points}
											x="x"
											y="y"
											r={3}
											fill={l.color}
											stroke="var(--bg)"
											strokeWidth={1}
											fillOpacity={lineOpacity(l.key)}
											strokeOpacity={lineOpacity(l.key)}
										/>
									{/if}
								{/each}
								<Pointer
									data={linePoints}
									x="x"
									maxDistance={1000}
									onupdate={(rows: Point[]) => (hoveredX = rows[0]?.x)}
								/>
							</Plot>
							{#if pointer?.chart === 'line' && lineReadout.length}
								{@render readout(
									xLabel(hoveredX ?? '', true),
									lineReadout.map((l) => ({ label: l.label, color: l.color, value: l.value! })),
									false
								)}
							{/if}
						{:else}<div class="chart-empty">No monthly data</div>{/if}
					</div>
				</section>
			{:else}
				<section aria-label="Region">
					<div class="chart-heading">
						<h2>Region{share ? ' (share)' : ''}</h2>
						<div class="segmented small" role="group" aria-label="Region level">
							<button
								aria-pressed={regionLevel === 'state'}
								onclick={() => update({ region: 'state' })}
							>
								State
							</button>
							<button
								aria-pressed={regionLevel === 'rto'}
								onclick={() => update({ region: 'rto' })}
							>
								RTO
							</button>
						</div>
					</div>
					{#if !loading && lines.length}{@render legend(lines)}{/if}
					{#if loading}{@render loader()}{:else if !topRegions.length}<div class="chart-empty">
							No data
						</div>
					{:else}{@render groupedBars('regions', topRegions, pickRegion)}{/if}
				</section>
			{/if}

			<section aria-label={kind.plural}>
				<h2>{kind.plural}{share ? ' (share)' : ''}</h2>
				{#if !loading && lines.length}{@render legend(lines)}{/if}
				{#if loading}{@render loader()}{:else if topCategories.length}
					{@render groupedBars('categories', topCategories, (key) => update({ category: key }))}
				{:else}<div class="chart-empty">No data</div>{/if}
			</section>
		</div>

		<section class="data-table compare-table" aria-label="Comparison table">
			<div class="table-tools">
				<div class="segmented small" role="group" aria-label="Table rows">
					{#each rowChoices[by] as choice (choice)}
						<button
							aria-pressed={rowKind === choice}
							onclick={() =>
								rowKind !== choice &&
								update({ rows: choice === 'category' ? '' : choice, sort: '', q: '' })}
						>
							{rowLabels[choice]}
						</button>
					{/each}
				</div>
			</div>
			{@render scrollbar()}
			<div
				class="table-scroll"
				bind:this={scroller}
				bind:clientWidth={viewWidth}
				onscroll={() => (scrolled = scroller?.scrollLeft ?? 0)}
			>
				<table bind:offsetWidth={tableWidth}>
					<thead>
						<tr>
							<th class="sticky" aria-sort={ariaSort('name')}>
								<div class="name-header">
									<button
										class="sort-button"
										onclick={() => update({ sort: nextSort('name'), q: search })}
									>
										{rowLabels[rowKind]}<span class="sort-mark" aria-hidden="true">
											{sortMark('name')}
										</span>
									</button>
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
							</th>
							{#each series as s, i (s.key)}
								{@const parts = headerParts(s.label)}
								<th class="numeric series-head" aria-sort={ariaSort(s.key)}>
									<button
										class="sort-button"
										title={s.label}
										onclick={() => update({ sort: nextSort(s.key), q: search })}
									>
										<span class="series-name">
											<span class="series-main">
												{#if i < lineLimit}{@render swatch(colorAt(i), 12)}{/if}{parts.main}
											</span>
											{#if parts.detail}<small>{parts.detail}</small>{/if}
										</span>
										<span class="sort-mark" aria-hidden="true">{sortMark(s.key)}</span>
									</button>
								</th>
							{/each}
						</tr>
						{#if !loading && series.length}
							<tr class="totals">
								<th class="sticky" scope="row">Total</th>
								{#each series as s (s.key)}
									<td class="numeric" title={s.offices ? exact(s.total) : 'No data'}>
										{#if s.offices}{fmtValue(s.total)}{:else}<span class="muted">—</span>{/if}
									</td>
								{/each}
							</tr>
						{/if}
					</thead>
					<tbody>
						{#if loading}<tr>
								<td colspan={series.length + 1 || 2} class="table-message">Loading…</td>
							</tr>{:else if !tableRows.length}<tr>
								<td colspan={series.length + 1 || 2} class="table-message">
									{search ? 'No matches' : 'No data'}
								</td>
							</tr>
						{:else}{#each tableRows as row (row.key)}{@const action = rowAction(row.key)}<tr>
									<td class="sticky">
										{#if action}
											<button
												class="row-link"
												title="Filter to {row.label}"
												onclick={() => update(action)}
											>
												{row.label}
											</button>
										{:else}{row.label}{/if}
									</td>
									{#each row.values as value, i (series[i].key)}
										<td class="numeric" title={value === undefined ? undefined : exact(value)}>
											{#if value === undefined}<span class="muted">—</span>{:else}{fmt(
													shown(value, i)
												)}{/if}
										</td>
									{/each}
								</tr>{/each}{/if}
					</tbody>
				</table>
			</div>
			{@render scrollbar()}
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
