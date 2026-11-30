import { useConfig } from '../api/queries';

export function Footer() {
  const { data, isError } = useConfig();
  return (
    <footer className="px-5 py-4 text-center text-sm text-ink-muted" aria-label="Environment">
      {data ? (
        <span>
          {data.env} &middot; v{data.version} &middot; {data.honesty_text}
        </span>
      ) : isError ? (
        <span>Environment details unavailable</span>
      ) : (
        <span>Loading environment&hellip;</span>
      )}
    </footer>
  );
}
