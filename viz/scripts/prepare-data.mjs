import { spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
const python =
	process.env.PYTHON || (existsSync('../.venv/bin/python') ? '../.venv/bin/python' : 'python3');
const result = spawnSync(python, ['scripts/prepare-data.py'], { stdio: 'inherit' });
process.exit(result.status ?? 1);
