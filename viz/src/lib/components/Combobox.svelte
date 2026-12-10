<script lang="ts">
	import { tick } from 'svelte';
	import Icon from './Icon.svelte';
	import { fuzzyFilter } from '../fuzzy';
	import type { Option } from '../data';

	const renderLimit = 150;

	let {
		label,
		options,
		value,
		onselect,
		multiple = false,
		disabled = false,
		class: className = ''
	}: {
		label: string;
		/** An option with value `''` stands for "everything" and clears the selection. */
		options: Option[];
		value: string[];
		onselect: (value: string[]) => void;
		multiple?: boolean;
		disabled?: boolean;
		class?: string;
	} = $props();

	const id = $props.id();
	let input = $state<HTMLInputElement>();
	let list = $state<HTMLUListElement>();
	let open = $state(false);
	let query = $state('');
	let highlighted = $state(0);

	// Keeps rapid successive toggles from racing the URL round trip.
	let draft = $state<string[]>();
	$effect(() => {
		void value;
		draft = undefined;
	});
	const chosen = $derived(new Set(draft ?? value));
	const isSelected = (option: Option) =>
		option.value === '' ? chosen.size === 0 : chosen.has(option.value);
	const summary = $derived.by(() => {
		const labels = [...chosen].map((v) => options.find((o) => o.value === v)?.label ?? v);
		if (!labels.length) return options.find((o) => o.value === '')?.label ?? '';
		return labels.length === 1 ? labels[0] : `${labels[0]} +${labels.length - 1}`;
	});
	const ordered = $derived(
		multiple && chosen.size
			? [
					...options.filter((o) => o.value === ''),
					...options.filter((o) => chosen.has(o.value)),
					...options.filter((o) => o.value !== '' && !chosen.has(o.value))
				]
			: options
	);
	const matches = $derived(fuzzyFilter(query, ordered, (o) => `${o.label} ${o.keywords ?? ''}`));
	const visible = $derived(matches.slice(0, renderLimit));

	function show() {
		if (disabled || open) return;
		query = '';
		open = true;
		highlighted = Math.max(0, ordered.findIndex(isSelected));
		void tick().then(scrollToHighlighted);
	}
	function hide() {
		open = false;
		query = '';
	}
	function choose(option: Option | undefined) {
		if (!option) return;
		if (option.value === '' || !multiple) {
			hide();
			const next = option.value === '' ? [] : [option.value];
			if (next.join() !== [...chosen].join()) onselect(next);
			return;
		}
		const next = chosen.has(option.value)
			? [...chosen].filter((v) => v !== option.value)
			: [...chosen, option.value];
		draft = next;
		onselect(next);
	}
	function scrollToHighlighted() {
		list?.children[highlighted]?.scrollIntoView({ block: 'nearest' });
	}
	function move(step: number) {
		if (!open) return show();
		if (!visible.length) return;
		highlighted = (highlighted + step + visible.length) % visible.length;
		void tick().then(scrollToHighlighted);
	}
	function onkeydown(event: KeyboardEvent) {
		const actions: Record<string, () => void> = {
			ArrowDown: () => move(1),
			ArrowUp: () => move(-1),
			PageDown: () => move(Math.min(10, visible.length - 1 - highlighted) || 1),
			PageUp: () => move(-Math.min(10, highlighted) || -1),
			Enter: () => (open ? choose(visible[highlighted]) : show()),
			Escape: () => {
				hide();
				input?.select();
			}
		};
		const action = actions[event.key];
		if (!action || (event.key === 'Escape' && !open)) return;
		event.preventDefault();
		action();
	}
</script>

<div class={['combobox', className, { open, disabled }]}>
	<label for="{id}-input">{label}</label>
	<div class="combobox-field">
		<input
			bind:this={input}
			id="{id}-input"
			type="text"
			role="combobox"
			autocomplete="off"
			spellcheck="false"
			aria-autocomplete="list"
			aria-expanded={open}
			aria-controls="{id}-list"
			aria-activedescendant={open && visible.length ? `${id}-option-${highlighted}` : undefined}
			{disabled}
			placeholder={summary}
			value={open ? query : summary}
			title={chosen.size > 1
				? [...chosen].map((v) => options.find((o) => o.value === v)?.label ?? v).join(', ')
				: undefined}
			onfocus={show}
			onclick={show}
			onblur={hide}
			oninput={(e) => {
				query = e.currentTarget.value;
				highlighted = 0;
				open = true;
				if (list) list.scrollTop = 0;
			}}
			{onkeydown}
		/>
		<button
			type="button"
			tabindex="-1"
			aria-hidden="true"
			{disabled}
			onpointerdown={(e) => {
				e.preventDefault();
				if (open) hide();
				else input?.focus();
			}}
		>
			<Icon name="chevron-down" size={14} />
		</button>
	</div>
	{#if open}
		<ul
			bind:this={list}
			id="{id}-list"
			role="listbox"
			aria-label={label}
			aria-multiselectable={multiple}
		>
			{#each visible as option, i (option.value)}
				<!-- svelte-ignore a11y_click_events_have_key_events -->
				<li
					id="{id}-option-{i}"
					role="option"
					aria-selected={isSelected(option)}
					class:highlighted={i === highlighted}
					onpointerdown={(e) => e.preventDefault()}
					onpointermove={() => (highlighted = i)}
					onclick={() => choose(option)}
				>
					{#if multiple}<span class="check" aria-hidden="true">
							{#if isSelected(option)}<Icon name="check" size={11} />{/if}
						</span>{/if}
					<span class="option-label">{option.label}</span>
					{#if option.detail}<small>{option.detail}</small>{/if}
				</li>
			{:else}
				<li class="empty" role="presentation">No matches</li>
			{/each}
			{#if matches.length > renderLimit}
				<li class="empty" role="presentation">
					{matches.length - renderLimit} more · keep typing to narrow
				</li>
			{/if}
		</ul>
	{/if}
</div>
