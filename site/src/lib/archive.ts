import { execFileSync } from 'node:child_process';
import matrix from '../../../advisories/matrix.json';

// Use the same TOML reader, field validation and release ordering as the installed command.
export function run(...args: string[]) {
  return execFileSync('python3', ['../bin/lookback', ...args], { encoding: 'utf8' }).trimEnd();
}
export type Entry = {
  id: string;
  title: string;
  class: string;
  severity: string;
  url: string;
  summary: string;
  workaround: string;
  status: Record<string, string>;
};
export const { releases, advisories }: { releases: string[]; advisories: Entry[] } = JSON.parse(
  run('list', '--json'),
);
export const results: Record<
  string,
  Record<string, { status: string; evidence: string }>
> = matrix.results;
export const metadata: Record<string, { measured: string; platform: string; banner: string }> =
  matrix.releases;
export const measured = Object.values(metadata)
  .map((r) => r.measured)
  .sort()
  .at(-1);
export const source = 'https://github.com/dass-blood/lookback/tree/main/advisories/';
export const repro = (id: string) => source.replace('/tree/', '/blob/') + id + '/repro.blood';
