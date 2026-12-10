<script lang="ts">
	let { name, size = 18 }: { name: keyof typeof paths; size?: number } = $props();
	const paths = {
		search: 'M21 21l-5-5 M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0',
		share:
			'M21 5a3 3 0 1 1-6 0 3 3 0 0 1 6 0 M9 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0 M21 19a3 3 0 1 1-6 0 3 3 0 0 1 6 0 M8.6 13.5l6.8 4 M15.4 6.5l-6.8 4',
		check: 'M20 6 9 17l-5-5',
		download: 'M12 3v12 M7 10l5 5 5-5 M4 17v4h16v-4',
		close: 'm6 6 12 12 M6 18 18 6',
		'chevron-down': 'm6 9 6 6 6-6',
		'filter-x': 'M13 3H2l8 9.5V19l4 2v-8.5l1-1.2 M22 3l-5 5 M17 3l5 5'
	};
</script>

<svg
	width={size}
	height={size}
	viewBox="0 0 24 24"
	fill="none"
	stroke="currentColor"
	stroke-width="1.75"
	stroke-linecap="round"
	stroke-linejoin="round"
	aria-hidden="true"
>
	<path d={paths[name]} />
</svg>
