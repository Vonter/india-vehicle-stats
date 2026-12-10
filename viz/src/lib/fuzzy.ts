const boundary = /[\s\-_/().,&:]/;

function isWordStart(text: string, index: number) {
	return index === 0 || boundary.test(text[index - 1]);
}

function editDistance(a: string, b: string) {
	let previous = Array.from({ length: b.length + 1 }, (_, i) => i);
	for (let i = 1; i <= a.length; i++) {
		const current = [i];
		for (let j = 1; j <= b.length; j++) {
			current[j] = Math.min(
				previous[j] + 1,
				current[j - 1] + 1,
				previous[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1)
			);
		}
		previous = current;
	}
	return previous[b.length];
}

function substringScore(token: string, text: string) {
	const index = text.indexOf(token);
	if (index < 0) return undefined;
	return 100 + token.length * 4 + (isWordStart(text, index) ? 60 : 0) - Math.min(index, 40);
}

function subsequenceScore(token: string, text: string) {
	let score = 0;
	let from = 0;
	let previous = -2;
	for (const char of token) {
		const found = text.indexOf(char, from);
		if (found < 0) return undefined;
		score += found === previous + 1 ? 6 : isWordStart(text, found) ? 5 : 1;
		score -= Math.min(found - from, 8) * 0.25;
		previous = found;
		from = found + 1;
	}
	return score;
}

function typoScore(token: string, text: string) {
	if (token.length < 4) return undefined;
	const allowed = token.length > 7 ? 2 : 1;
	let best = Infinity;
	for (const word of text.split(boundary)) {
		if (!word) continue;
		best = Math.min(best, editDistance(token, word.slice(0, token.length)));
		best = Math.min(best, editDistance(token, word));
	}
	return best <= allowed ? 10 - best * 4 : undefined;
}

/** Scores how well `query` matches `text`; undefined when it doesn't match at all. Tokens may appear in any order and tolerate small typos. */
export function fuzzyScore(query: string, text: string) {
	const haystack = text.toLowerCase();
	const tokens = query.toLowerCase().trim().split(/\s+/).filter(Boolean);
	let total = 0;
	for (const token of tokens) {
		const score =
			substringScore(token, haystack) ??
			subsequenceScore(token, haystack) ??
			typoScore(token, haystack);
		if (score === undefined) return undefined;
		total += score;
	}
	const phrase = query.toLowerCase().trim();
	if (tokens.length > 1 && haystack.includes(phrase)) total += 80;
	if (haystack === phrase) total += 200;
	return total;
}

/** Filters and ranks items by fuzzy relevance; equal scores keep their original order. */
export function fuzzyFilter<T>(query: string, items: T[], text: (item: T) => string) {
	if (!query.trim()) return items;
	return items
		.map((item, index) => ({ item, index, score: fuzzyScore(query, text(item)) }))
		.filter(
			(match): match is { item: T; index: number; score: number } => match.score !== undefined
		)
		.sort((a, b) => b.score - a.score || a.index - b.index)
		.map((match) => match.item);
}
