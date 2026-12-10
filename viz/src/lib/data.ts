export type Office = { state: string; code: number; name: string };
export type Manifest = {
	version: number;
	files: Record<string, number>;
	years: number[];
	metrics: string[];
	rtos: Office[];
	rows: number;
	frequency?: {
		states: Record<string, number>;
		rtos: Record<string, number>;
	};
};
export type Filters = {
	years: number[];
	months: number[];
	states: string[];
	/** Office keys in `STATE:CODE` form. */
	rtos: string[];
	metric: string;
	values: string[];
};
export type Option = { value: string; label: string; detail?: string; keywords?: string };
export type Entry = { key: string; label: string; value: number };
/** The filter whose selected values become separate series in the Compare view. */
export type CompareBy = 'state' | 'rto' | 'year' | 'month';
export const compareModes: CompareBy[] = ['state', 'rto', 'year', 'month'];
export type Series = {
	key: string;
	label: string;
	total: number;
	offices: number;
	/** Monthly totals keyed `YYYY-MM`, or `MM` when comparing years. Empty when comparing months. */
	trend: Entry[];
	byName: Entry[];
	byState: Entry[];
	byOffice: Entry[];
};
export type QueryResult = {
	byState: Entry[];
	byOffice: Entry[];
	/** Monthly totals in `YYYY-MM` order. */
	trend: Entry[];
	byName: Entry[];
	/** Every value of the metric with its total ignoring the category filter, for filter options. */
	names: Entry[];
	/** One entry per compared value, present only for Compare queries. */
	series?: Series[];
	total: number;
	observations: number;
	offices: number;
	reportedMonths: number;
	bytes: number;
	elapsed: number;
};
export const months = [
	'Jan',
	'Feb',
	'Mar',
	'Apr',
	'May',
	'Jun',
	'Jul',
	'Aug',
	'Sep',
	'Oct',
	'Nov',
	'Dec'
];
export const states: Record<string, string> = {
	AN: 'Andaman & Nicobar Islands',
	AP: 'Andhra Pradesh',
	AR: 'Arunachal Pradesh',
	AS: 'Assam',
	BR: 'Bihar',
	CG: 'Chhattisgarh',
	CH: 'Chandigarh',
	DD: 'Daman & Diu',
	DL: 'Delhi',
	DN: 'Dadra & Nagar Haveli',
	GA: 'Goa',
	GJ: 'Gujarat',
	HP: 'Himachal Pradesh',
	HR: 'Haryana',
	JH: 'Jharkhand',
	JK: 'Jammu & Kashmir',
	KA: 'Karnataka',
	KL: 'Kerala',
	LA: 'Ladakh',
	LD: 'Lakshadweep',
	MH: 'Maharashtra',
	ML: 'Meghalaya',
	MN: 'Manipur',
	MP: 'Madhya Pradesh',
	MZ: 'Mizoram',
	NL: 'Nagaland',
	OD: 'Odisha',
	OR: 'Odisha',
	PB: 'Punjab',
	PY: 'Puducherry',
	RJ: 'Rajasthan',
	SK: 'Sikkim',
	TN: 'Tamil Nadu',
	TR: 'Tripura',
	TS: 'Telangana',
	TG: 'Telangana',
	UK: 'Uttarakhand',
	UP: 'Uttar Pradesh',
	UT: 'Uttarakhand',
	WB: 'West Bengal'
};
export const defaultMetric = 'Registration Manufacturer';

const dimensions: Record<string, [singular: string, plural: string]> = {
	'Permit (Total)': ['Permit', 'Permits'],
	'Permit Category': ['Permit category', 'Permit categories'],
	'Permit Purpose': ['Permit purpose', 'Permit purposes'],
	'Permit Type': ['Permit type', 'Permit types'],
	'Registration Category': ['Vehicle category', 'Vehicle categories'],
	'Registration Class': ['Vehicle class', 'Vehicle classes'],
	'Registration Fuel': ['Fuel', 'Fuels'],
	'Registration Manufacturer': ['Manufacturer', 'Manufacturers'],
	'Registration Standard': ['Emission standard', 'Emission standards'],
	'Revenue (Fee)': ['Fee', 'Fees'],
	'Revenue (Tax)': ['Tax', 'Taxes'],
	'Revenue (Total)': ['Receipt', 'Receipts'],
	'Revenue (YTD)': ['Receipt', 'Receipts'],
	Transaction: ['Transaction type', 'Transaction types'],
	'Transaction (Total)': ['Transaction type', 'Transaction types'],
	'Transaction (YTD)': ['Transaction type', 'Transaction types']
};
/** What a metric's values are, e.g. "Manufacturer" for Registration Manufacturer. */
export const dimension = (metric: string) => {
	const [singular, plural] = dimensions[metric] ?? ['Category', 'Categories'];
	return { singular, plural };
};
export const number = (n: number) => new Intl.NumberFormat('en-IN').format(n);
const twoDecimals = new Intl.NumberFormat('en-IN', {
	minimumFractionDigits: 2,
	maximumFractionDigits: 2
});
/** Lakh/crore notation with two decimals from one lakh upwards; smaller values stay whole. */
export const compact = (n: number) => {
	const size = Math.abs(n);
	if (size >= 1e7) return `${twoDecimals.format(n / 1e7)}Cr`;
	if (size >= 1e5) return `${twoDecimals.format(n / 1e5)}L`;
	return number(Math.round(n));
};

/** About five axis ticks on steps that stay distinct once rounded to two-decimal lakh or crore. */
export function axisTicks(max: number) {
	if (!(max > 0)) return [0];
	const rough = max / 5;
	const magnitude = 10 ** Math.floor(Math.log10(rough));
	const nice = [1, 2, 5, 10].map((m) => m * magnitude).find((step) => step >= rough) ?? rough;
	const unit = max >= 1e7 ? 1e5 : max >= 1e5 ? 1e3 : 1;
	const step = Math.max(unit, Math.ceil(nice / unit) * unit);
	return Array.from({ length: Math.floor(max / step) + 1 }, (_, i) => i * step);
}

const acronyms = new Set(
	'AC ARTO BH BOV CEV DTO EIB EKYC EV HQ HRTC HTV ICE KBS KMA LLP LPV MPV MVI NCR RLA RTA SDM SRTO STA TSR UO'.split(
		' '
	)
);
const lowercaseNames = new Set(['LTD', 'PVT', 'MFG', 'PLTD']);
const minorWords = new Set('a an and as at by for in of on or the to via with'.split(' '));
const romanNumeral = /^(I{1,3}|IV|VI{0,3}|IX|X)$/;

function titleWord(word: string, first: boolean) {
	const upper = word.toUpperCase();
	const lower = word.toLowerCase();
	if (/\d/.test(word) || romanNumeral.test(upper) || acronyms.has(upper)) return upper;
	if (!first && minorWords.has(lower)) return lower;
	if (word === upper && word.length <= 4 && !/[AEIOU]/.test(word) && !lowercaseNames.has(word))
		return word;
	if (word !== upper && word !== lower) return word;
	return lower[0].toUpperCase() + lower.slice(1);
}

/** Title-cases source labels while keeping acronyms (CNG, LMV, TVS), roman numerals and codes intact. */
export function titleCase(text: string) {
	let first = true;
	return text
		.replace(/\s+/g, ' ')
		.trim()
		.split(/([^A-Za-z0-9]+)/)
		.map((part) => {
			if (!/[A-Za-z0-9]/.test(part)) return part;
			const word = titleWord(part, first);
			first = false;
			return word;
		})
		.join('');
}

export const officeKey = (state: string, code: number | string) => `${state}:${code}`;

/** Renders offices as `KA01 (Bengaluru Central)`: source names lose their code suffix and the word "RTO". */
export function officeLabel(state: string, code: number | string, name: string) {
	const id = `${state}${String(code).padStart(2, '0')}`;
	const cleaned = titleCase(
		name
			.replace(/\s*-?\s*[A-Z]{2}\s*\d+\s*$/i, '')
			.replace(/\bRTO\b/gi, ' ')
			.replace(/\s+/g, ' ')
			.replace(/^[\s,-]+|[\s,-]+$/g, '')
	);
	return cleaned ? `${id} (${cleaned})` : id;
}

/** One label per office; the source lists some offices under several name variants. */
export function officeLabels(offices: Office[]) {
	const labels = new Map<string, string>();
	for (const o of offices) {
		const key = officeKey(o.state, o.code);
		if (!labels.has(key)) labels.set(key, officeLabel(o.state, o.code, o.name));
	}
	return labels;
}
