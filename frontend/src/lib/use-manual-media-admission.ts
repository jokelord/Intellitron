import {useCallback, useEffect, useRef} from 'react';
import {getAccessSnapshot, subscribeAccess} from './access-security';

/** Each manual media operation belongs to one mounted, uninterrupted admission. */
export function useManualMediaAdmission(getDraftSignal?: () => AbortSignal, onDenied?: () => void) {
  const lifetime = useRef({mounted:false, generation:0});
  useEffect(() => {
    const owner = lifetime.current;
    owner.mounted = true;
    const unsubscribe = subscribeAccess(() => {
      if (!getAccessSnapshot().status?.authenticated) {owner.generation++;onDenied?.();}
    });
    return () => {owner.mounted=false;owner.generation++;unsubscribe();};
  }, [onDenied]);
  return useCallback(() => {
    const owner = lifetime.current;
    const generation = owner.generation;
    const signal = getDraftSignal?.();
    const admitted = Boolean(owner.mounted && getAccessSnapshot().status?.authenticated);
    return {
      signal,
      isCurrent: () => admitted && owner.mounted && generation === owner.generation
        && !signal?.aborted && Boolean(getAccessSnapshot().status?.authenticated),
    };
  }, [getDraftSignal]);
}
