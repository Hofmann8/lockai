'use client';

import { useEffect, useRef } from 'react';
import { closeOnBack } from './lockapp';

/** 弹层打开期间，手机返回键和侧滑返回先关它，而不是离开页面 */
export function useCloseOnBack(open: boolean, onClose: () => void) {
  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    if (!open) return;
    return closeOnBack(() => onCloseRef.current());
  }, [open]);
}
