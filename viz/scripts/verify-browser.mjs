import { chromium } from 'playwright';
import { spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import assert from 'node:assert/strict';
const python =
	process.env.PYTHON || (existsSync('../.venv/bin/python') ? '../.venv/bin/python' : 'python3');
const source = spawnSync(python, ['scripts/verify-data.py'], { encoding: 'utf8' });
if (source.status) throw new Error(source.stderr);
const cases = JSON.parse(source.stdout);
const browser = await chromium.launch(
	process.env.PLAYWRIGHT_CHANNEL ? { channel: process.env.PLAYWRIGHT_CHANNEL } : {}
);
const errors = [];
try {
	const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
	page.on('pageerror', (e) => errors.push(e.message));
	const root = process.env.VIZ_URL || 'http://127.0.0.1:5173';
	for (const { path, expected, ...params } of cases) {
		const query = new URLSearchParams(
			Object.entries(params).flatMap(([key, value]) =>
				(Array.isArray(value) ? value : [value]).map((item) => [key, String(item)])
			)
		);
		await page.goto(`${root}${path}?${query}`);
		await page.waitForFunction(
			() => document.querySelector('main')?.getAttribute('data-query-state') === 'ready'
		);
		const value = await page.locator('[data-testid=total]').getAttribute('title');
		assert.equal(Number(value?.replaceAll(',', '')), expected, JSON.stringify(params));
		assert.equal(await page.locator('[role="alert"]').count(), 0);
		console.log(`PASS source total: ${path} ${JSON.stringify(params)} = ${expected}`);
	}
	const ready = () =>
		page.waitForFunction(
			() => document.querySelector('main')?.getAttribute('data-query-state') === 'ready'
		);
	await page.goto(root + '/');
	await ready();
	assert.equal(
		await page.getByRole('combobox', { name: 'Metric' }).inputValue(),
		'Registration Manufacturer'
	);
	assert.equal(await page.getByRole('button', { name: 'Clear filters' }).count(), 0);
	assert.match(
		await page.locator('.summary').innerText(),
		/registrations across [\d,]+ RTOs in \d+ months/
	);
	const valueOptions = page.locator(
		'#' + (await page.getByRole('combobox', { name: 'Manufacturer' }).getAttribute('aria-controls'))
	);
	await page.getByRole('combobox', { name: 'Manufacturer' }).click();
	const totals = await valueOptions.locator('small').allInnerTexts();
	assert.ok(totals.length > 25, 'Manufacturer values listed with totals');
	await page.getByRole('combobox', { name: 'Manufacturer' }).fill('maruti szuki');
	assert.match(await valueOptions.getByRole('option').first().innerText(), /Maruti Suzuki/);
	await page.keyboard.press('Escape');
	await page
		.locator('.charts .chart')
		.nth(0)
		.hover({ position: { x: 300, y: 40 } });
	await page.locator('.tooltip').waitFor();
	assert.match(await page.locator('.tooltip').innerText(), /Click to drill down/);
	await page
		.locator('.charts .chart')
		.nth(1)
		.hover({ position: { x: 300, y: 120 } });
	assert.match(
		await page.locator('.tooltip').innerText(),
		/registrations[\s\S]*Click to drill down/
	);
	assert.doesNotMatch(await page.locator('.tooltip').innerText(), /%/);
	assert.deepEqual(await page.locator('.charts h2').allInnerTexts(), [
		'States',
		'Months',
		'Manufacturers'
	]);
	assert.equal(
		await page.getByRole('combobox', { name: 'Manufacturer' }).getAttribute('placeholder'),
		'All manufacturers'
	);
	assert.ok(await page.getByRole('link', { name: 'Manufacturer', exact: true }).isVisible());
	const sortBy = (name) => page.getByRole('columnheader').getByRole('button', { name });
	const sortParam = () => new URL(page.url()).searchParams.get('sort');
	for (const expected of ['share-desc', 'share-asc', null]) {
		await sortBy('Share').click();
		await page.waitForFunction(
			(value) => new URL(location.href).searchParams.get('sort') === value,
			expected
		);
		assert.equal(sortParam(), expected);
	}
	await sortBy('Registrations').click();
	await page.waitForFunction(
		() => new URL(location.href).searchParams.get('sort') === 'value-desc'
	);
	await sortBy('Registrations').click();
	await page.waitForFunction(() => new URL(location.href).searchParams.get('sort') === 'value-asc');
	const ascending = await page
		.locator('tbody td.numeric[title]')
		.evaluateAll((cells) =>
			cells.map((cell) => Number(cell.getAttribute('title').replaceAll(',', '')))
		);
	assert.deepEqual(
		ascending,
		[...ascending].sort((a, b) => a - b),
		'Ascending value sort'
	);
	assert.equal(await page.locator('th[aria-sort="ascending"]').count(), 1);
	await sortBy('State').click();
	await page.waitForFunction(() => new URL(location.href).searchParams.get('sort') === 'name-asc');
	await sortBy('State').click();
	await page.waitForFunction(() => new URL(location.href).searchParams.get('sort') === 'name-desc');
	const names = await page.locator('tbody .row-link').allInnerTexts();
	assert.deepEqual(
		names,
		[...names].sort((a, b) => b.localeCompare(a)),
		'Descending name sort'
	);

	await page.goto(`${root}/?year=${cases[0].year}&metric=Registration+Category`);
	await ready();
	const region = page.getByRole('combobox', { name: 'State' });
	await region.click();
	assert.match(
		await page.getByRole('listbox', { name: 'State' }).getByRole('option').nth(1).innerText(),
		/Uttar Pradesh/,
		'States ordered by registrations'
	);
	await region.fill('karntaka');
	await region.press('Enter');
	await region.press('Escape');
	await page.waitForFunction(
		() =>
			new URL(location.href).searchParams.get('state') === 'KA' &&
			document.querySelector('main')?.getAttribute('data-query-state') === 'ready'
	);
	assert.equal(
		Number((await page.locator('[data-testid=total]').getAttribute('title')).replaceAll(',', '')),
		cases[1].expected
	);
	await page.goBack();
	await page.waitForFunction(
		() =>
			!new URL(location.href).searchParams.get('state') &&
			document.querySelector('main')?.getAttribute('data-query-state') === 'ready'
	);
	const year = page.getByRole('combobox', { name: 'Year' });
	await year.click();
	await year.fill(String(cases[0].year - 1));
	await year.press('Enter');
	await year.press('Escape');
	await page.waitForFunction(
		() =>
			new URL(location.href).searchParams.getAll('year').length === 2 &&
			document.querySelector('main')?.getAttribute('data-query-state') === 'ready'
	);
	assert.equal(await year.inputValue(), `${cases[0].year} +1`);
	await year.click();
	await year.fill(String(cases[0].year - 1));
	await year.press('Enter');
	await year.press('Escape');
	await page.waitForFunction(
		() =>
			new URL(location.href).searchParams.getAll('year').length === 1 &&
			document.querySelector('main')?.getAttribute('data-query-state') === 'ready'
	);
	await page.getByRole('button', { name: 'Next page' }).click();
	assert.match(await page.locator('.table-bottom').innerText(), /26–36/);
	await page.getByRole('textbox', { name: 'Search table' }).fill('Karnataka');
	await page.waitForFunction(() => new URL(location.href).searchParams.get('q') === 'Karnataka');
	assert.equal(await page.locator('tbody tr').count(), 1);
	assert.match(await page.locator('tbody').innerText(), /Karnataka/);
	const downloadEvent = page.waitForEvent('download');
	await page.getByRole('button', { name: 'Export CSV' }).click();
	const download = await downloadEvent;
	assert.match(download.suggestedFilename(), /\.csv$/);
	await page.reload();
	await page.waitForFunction(
		() => document.querySelector('main')?.getAttribute('data-query-state') === 'ready'
	);
	assert.equal(await page.getByRole('textbox', { name: 'Search table' }).inputValue(), 'Karnataka');
	await page.setViewportSize({ width: 390, height: 844 });
	await page.screenshot({ path: '/tmp/vahan-mobile.png', fullPage: true });
	assert.equal(
		await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
		true,
		'Mobile page overflows'
	);
	await page.getByRole('button', { name: 'Clear filters' }).click();
	await page.waitForFunction(() => !new URL(location.href).search);
	assert.equal(await page.getByRole('button', { name: 'Clear filters' }).count(), 0);
	await page.goto(`${root}/rto?state=KA&year=${cases[0].year - 1}&sort=name-asc&q=Bengaluru`);
	await ready();
	await page.getByRole('link', { name: 'RTO', exact: true }).click();
	await page.waitForFunction(() => new URL(location.href).search === '?sort=name-asc');

	await page.goto(`${root}/?q=Karnataka`);
	await ready();
	await page.getByRole('button', { name: 'Karnataka' }).click();
	await page.waitForFunction(() => location.pathname.endsWith('/rto'));
	assert.equal(new URL(page.url()).search, '?state=KA', 'Drilling down clears the table search');

	await page.goto(`${root}/category?metric=Registration+Fuel&category=PETROL`);
	await ready();
	assert.equal(
		await page.getByRole('button', { name: 'Next page' }).count(),
		0,
		'Single-page tables hide paging'
	);
	assert.equal(await page.getByRole('button', { name: 'Export CSV' }).count(), 1);

	const columnTotals = () =>
		page
			.locator('.compare-table .totals td')
			.evaluateAll((cells) =>
				cells.map((cell) => Number(cell.getAttribute('title').replaceAll(',', '')))
			);
	const [compareRtos, singleRto, march] = [cases[8], cases[11], cases[12]];
	await page.goto(
		`${root}/compare?by=rto&rto=KA:1&rto=TN:1&year=${compareRtos.year}&metric=Registration+Category`
	);
	await ready();
	const rtoTotals = await columnTotals();
	assert.equal(rtoTotals.length, 2, 'One column per compared RTO');
	assert.equal(rtoTotals[0], singleRto.expected, 'Compared RTO column matches its source total');
	assert.equal(
		rtoTotals[0] + rtoTotals[1],
		compareRtos.expected,
		'Compared RTO columns add up to the combined total'
	);
	assert.match(await page.locator('.summary').innerText(), /Comparing 2 RTOs/);
	assert.equal(
		await page.locator('.legend').first().locator('li').count(),
		2,
		'Legend lists each RTO'
	);
	assert.equal(await page.locator('.legend').count(), 2, 'Both charts have a legend');
	await page.goto(`${root}/compare?by=month&state=KA&year=${march.year}&metric=Registration+Fuel`);
	await ready();
	const marchColumn = await page
		.locator('.compare-table thead th.series-head')
		.allInnerTexts()
		.then((heads) => heads.findIndex((head) => head.includes('Mar')));
	assert.equal((await columnTotals())[marchColumn], march.expected, 'Month column total');
	await page
		.getByRole('group', { name: 'Compare by' })
		.getByRole('button', { name: 'RTO' })
		.click();
	await page.waitForFunction(
		() => new URL(location.href).searchParams.getAll('rto').length === 5,
		null,
		{ timeout: 10000 }
	);
	const switched = new URL(page.url()).searchParams;
	assert.equal(switched.get('by'), 'rto', 'Mode switch seeds RTOs');
	assert.deepEqual(
		[switched.getAll('state'), switched.getAll('year'), switched.get('metric')],
		[[], [], 'Registration Fuel'],
		'Mode switch resets filters but keeps the metric'
	);
	assert.ok(
		switched.getAll('rto').some((key) => !key.startsWith('KA:')),
		'Seeded RTOs come from all of India once the state filter resets'
	);
	await ready();
	await page
		.getByRole('group', { name: 'Compare by' })
		.getByRole('button', { name: 'Year' })
		.click();
	await page.waitForFunction(() => new URL(location.href).searchParams.get('by') === 'year');
	assert.deepEqual(
		[
			new URL(page.url()).searchParams.getAll('rto'),
			new URL(page.url()).searchParams.getAll('year').length
		],
		[[], 2],
		'Year mode starts from no RTOs and two years'
	);
	await ready();
	await page.goto(`${root}/compare?by=state`);
	await ready();
	await page.getByRole('button', { name: 'Compare the 5 largest states' }).click();
	await page.waitForFunction(
		() => new URL(location.href).searchParams.getAll('state').length === 5
	);
	await ready();
	assert.equal((await columnTotals()).length, 5, 'Seeded states become columns');
	const compareBy = (name) =>
		page.getByRole('group', { name: 'Compare by' }).getByRole('button', { name }).click();
	await compareBy('RTO');
	await page.waitForFunction(() => new URL(location.href).searchParams.getAll('rto').length === 5);
	await ready();
	await compareBy('State');
	await page.waitForFunction(() => new URL(location.href).searchParams.get('by') === 'state');
	await ready();
	assert.deepEqual(
		new URL(page.url()).searchParams.getAll('rto'),
		[],
		'Comparing states drops the RTO filter'
	);
	assert.ok(
		(await columnTotals()).every((total) => total > 0),
		'Every compared state has data after switching back from RTOs'
	);
	await page.goto(
		`${root}/compare?by=state&year=${compareRtos.year}&state=KA&state=TN&state=MH&rto=MH:12`
	);
	await ready();
	assert.match(
		await page.locator('.compare-note').innerText(),
		/Karnataka, Tamil Nadu have none of the selected RTOs/
	);
	await page.getByRole('button', { name: 'Clear the RTO filter' }).click();
	await page.waitForFunction(() => !new URL(location.href).searchParams.has('rto'));
	await ready();
	assert.ok(
		(await columnTotals()).every((total) => total > 0),
		'Clearing RTOs fills every state'
	);
	await page.goto(`${root}/compare?by=state`);
	await ready();
	await page.getByRole('button', { name: 'Compare the 5 largest states' }).click();
	await page.waitForFunction(
		() => new URL(location.href).searchParams.getAll('state').length === 5
	);
	await ready();
	await page
		.getByRole('group', { name: 'Values or shares' })
		.getByRole('button', { name: 'Share' })
		.click();
	await page.waitForFunction(() => new URL(location.href).searchParams.get('show') === 'share');
	assert.match(await page.locator('.compare-table tbody td.numeric').first().innerText(), /%$/);
	assert.equal(
		await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
		true,
		'Compare page overflows'
	);
	await page.getByRole('link', { name: 'State', exact: true }).click();
	await page.waitForFunction(() => location.pathname === '/' || location.pathname.endsWith('/'));
	assert.equal(new URL(page.url()).searchParams.get('by'), null, 'Leaving Compare drops its mode');
	await page.goto(`${root}/rto?year=${compareRtos.year}&rto=KA:1&rto=TN:1`);
	await ready();
	await page.getByRole('link', { name: 'Compare', exact: true }).click();
	await page.waitForFunction(() => location.pathname.endsWith('/compare'));
	assert.equal(new URL(page.url()).searchParams.get('by'), 'rto', 'Compare infers RTOs');

	const karnataka = cases[1];
	await page.goto(
		`${root}/compare?by=year&year=${karnataka.year}&year=${karnataka.year - 1}&metric=Registration+Category`
	);
	await ready();
	const chartHeadings = await page.locator('.charts h2').allInnerTexts();
	assert.equal(chartHeadings[0], 'Region', 'Comparing years shows the Region chart');
	assert.ok(!chartHeadings.includes('Months'), 'Comparing years drops the Months chart');
	assert.equal(
		await page
			.getByRole('button', { name: 'Filter to Karnataka' })
			.locator('.bar-value')
			.first()
			.innerText(),
		`${(karnataka.expected / 1e5).toFixed(2)}L`,
		'Region bar matches the source total'
	);
	await page
		.getByRole('group', { name: 'Region level' })
		.getByRole('button', { name: 'RTO' })
		.click();
	await page.waitForFunction(() => new URL(location.href).searchParams.get('region') === 'rto');
	assert.match(
		await page.locator('.charts section[aria-label="Region"] .bar-label').first().innerText(),
		/^[A-Z]{2}\d{2}/,
		'Region toggle switches to RTOs'
	);
	await page.goto(`${root}/compare?by=month&state=KA&year=${karnataka.year}`);
	await ready();
	assert.deepEqual(await page.locator('.charts h2').allInnerTexts(), ['Region', 'Manufacturers']);
	const firstRegion = page.locator('section[aria-label="Region"] .bar-group').first();
	assert.match(await firstRegion.innerText(), /^KA\d{2}/, 'A single state shows its RTOs');
	await firstRegion.click();
	await page.waitForFunction(() => new URL(location.href).searchParams.getAll('rto').length === 1);
	await ready();

	const compareMode = (name) =>
		page.getByRole('group', { name: 'Compare by' }).getByRole('button', { name }).click();
	await page.goto(`${root}/compare?by=rto&rto=KA:1&rto=KA:3`);
	await ready();
	await compareMode('Month');
	await page.waitForFunction(() => new URL(location.href).searchParams.get('by') === 'month');
	const today = new Date();
	const pastFive = Array.from(
		{ length: 5 },
		(_, i) => new Date(today.getFullYear(), today.getMonth() - 5 + i, 1)
	);
	assert.deepEqual(
		new URL(page.url()).searchParams.getAll('month').map(Number),
		[...new Set(pastFive.map((d) => d.getMonth() + 1))],
		'Month mode starts from the past five complete months'
	);
	await ready();

	const rowsToggle = page.getByRole('group', { name: 'Table rows' });
	await page.goto(
		`${root}/compare?by=year&year=${karnataka.year}&year=${karnataka.year - 1}&metric=Registration+Category`
	);
	await ready();
	assert.deepEqual(
		await rowsToggle.getByRole('button').allTextContents(),
		['Vehicle category', 'State', 'RTO', 'Month'],
		'Year comparison offers category, state, RTO and month rows'
	);
	await rowsToggle.getByRole('button', { name: 'State' }).click();
	await page.waitForFunction(() => new URL(location.href).searchParams.get('rows') === 'state');
	const karnatakaRow = page.locator('.compare-table tbody tr', { hasText: 'Karnataka' });
	assert.equal(
		Number(
			(await karnatakaRow.locator('td.numeric').first().getAttribute('title')).replaceAll(',', '')
		),
		karnataka.expected,
		'State rows hold exact state totals per year'
	);
	await rowsToggle.getByRole('button', { name: 'Month' }).click();
	await page.waitForFunction(() => new URL(location.href).searchParams.get('rows') === 'month');
	assert.equal(
		await page.locator('.compare-table tbody .row-link').first().innerText(),
		'Jan',
		'Month rows run in calendar order'
	);
	await page.goto(`${root}/compare?by=state&state=KA&state=TN&year=${karnataka.year}`);
	await ready();
	assert.deepEqual(
		await rowsToggle.getByRole('button').allTextContents(),
		['Manufacturer', 'RTO', 'Month'],
		'State comparison offers category, RTO and month rows'
	);

	const mobile = await browser.newContext({
		viewport: { width: 390, height: 844 },
		hasTouch: true,
		isMobile: true
	});
	const phone = await mobile.newPage();
	phone.on('pageerror', (e) => errors.push(e.message));
	await phone.goto(`${root}/?metric=Registration+Category`);
	await phone.waitForFunction(
		() => document.querySelector('main')?.getAttribute('data-query-state') === 'ready'
	);
	const ranking = phone.locator('.charts .chart').nth(0);
	await ranking.scrollIntoViewIfNeeded();
	await ranking.tap({ position: { x: 250, y: 22 } });
	await phone.waitForFunction(() => location.pathname.endsWith('/rto'));
	assert.ok(new URL(phone.url()).searchParams.get('state'), 'Tapping a bar drills down on touch');
	await mobile.close();
	assert.deepEqual(errors, [], 'Browser errors');
	console.log(
		'PASS default metric, fuzzy filters, frequency ordering, chart tooltips, pagination, search permalink, CSV download, mobile overflow, multi-year selection, clear filters, nav reset, drill clears search, single-page table, touch drill-down, three charts, metric-named category, tri-state sorting, compare columns, compare seeding and shares; no browser exceptions'
	);
} finally {
	await browser.close();
}
