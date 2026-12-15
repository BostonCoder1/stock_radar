'use client';
import { useCallback, useEffect, useMemo, useState } from 'react';

/** Results belong to the current request; changing inputs cannot expose stale data. */
export function useAsync<T>(load: (signal?: AbortSignal) => Promise<T>, deps: readonly unknown[]) {
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const run = useCallback(load, deps);
  const [nonce, setNonce] = useState(0);
  const key = useMemo(() => ({ run, nonce }), [run, nonce]);
  const [state, setState] = useState<{ key: object | null; data: T | null; error: string | null; loading: boolean }>({ key: null, data: null, error: null, loading: true });
  useEffect(() => {
    const controller = new AbortController(); let active = true;
    setState({ key, data: null, error: null, loading: true });
    Promise.resolve().then(() => run(controller.signal))
      .then((data) => { if (active) setState({ key, data, error: null, loading: false }); })
      .catch((error: unknown) => { if (active) setState({ key, data: null, error: error instanceof Error ? error.message : 'Request failed.', loading: false }); });
    return () => { active = false; controller.abort(); };
  }, [key, run]);
  return { data: state.key === key ? state.data : null, error: state.key === key ? state.error : null, loading: state.key !== key || state.loading, reload: () => setNonce((n) => n + 1) };
}
