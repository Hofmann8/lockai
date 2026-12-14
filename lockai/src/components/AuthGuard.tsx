'use client';

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { loadAuth, onAuthStateChange } from '@/lib/auth';
import { capturePrefill } from '@/lib/prefill';
import { LockMark } from '@/components/brand/LockMark';

interface AuthGuardProps {
  children: React.ReactNode;
}

/**
 * AuthGuard component - protects routes from unauthenticated access
 * Redirects to login page if user is not authenticated
 */
export function AuthGuard({ children }: AuthGuardProps) {
  const router = useRouter();
  const [isChecking, setIsChecking] = useState(true);
  const [isAuthed, setIsAuthed] = useState(false);

  useEffect(() => {
    // 直接打开 /chat?q=… 又还没登录时，跳去登录前先把这句话收起来
    capturePrefill();
    let alive = true;
    const apply = (authed: boolean) => {
      setIsAuthed(authed);
      if (!authed) router.push('/');
    };
    void loadAuth().then((state) => {
      if (!alive) return;
      apply(state.isAuthenticated);
      setIsChecking(false);
    });
    const unsubscribe = onAuthStateChange((state) => apply(state.isAuthenticated));
    return () => {
      alive = false;
      unsubscribe();
    };
  }, [router]);

  // Show loading state while checking authentication
  if (isChecking) {
    return (
      <div className="flex min-h-dvh items-center justify-center bg-bg">
        <LockMark size={32} state="busy" className="text-fg" />
      </div>
    );
  }

  // Don't render children if not authenticated
  if (!isAuthed) {
    return null;
  }

  return <>{children}</>;
}
