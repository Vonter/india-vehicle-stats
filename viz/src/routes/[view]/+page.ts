import { error } from '@sveltejs/kit';

export function load({ params }: { params: { view: string } }) {
	if (!['rto', 'month', 'category', 'compare'].includes(params.view)) error(404, 'View not found');
}
