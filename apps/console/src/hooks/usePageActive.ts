import { useEffect, useState } from 'react';
import { isPageVisible, onPageVisibilityChange } from '../utils/pageVisibility';

/**
 * False once the tab has stayed hidden for `graceMs`, true again as soon as it
 * is shown. The grace keeps a quick tab switch from tearing a live connection
 * down and reopening it, while a tab left in the background lets it go.
 */
export function usePageActive(graceMs: number): boolean {
    const [active, setActive] = useState(true);

    useEffect(() => {
        let timer: ReturnType<typeof setTimeout> | undefined;
        const apply = (visible: boolean) => {
            clearTimeout(timer);
            timer = undefined;
            if (visible) setActive(true);
            else timer = setTimeout(() => setActive(false), graceMs);
        };
        // A tab opened in the background starts its grace period right away.
        if (!isPageVisible()) apply(false);
        const unsubscribe = onPageVisibilityChange(apply);
        return () => {
            clearTimeout(timer);
            unsubscribe();
        };
    }, [graceMs]);

    return active;
}
