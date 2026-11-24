'use client';

import { useEffect } from 'react';
import { useRouter } from 'next/navigation';

/**
 * 旧版登录的回调页（LockAuth 把令牌拼在地址里跳回来）。现在登录在后端完成（/api/auth/callback），
 * 这里只接住旧链接：带着的令牌不用，直接回首页重新登录。过渡期结束后可以删掉
 */
export default function LegacyCallbackPage() {
  const router = useRouter();
  useEffect(() => {
    router.replace('/');
  }, [router]);
  return null;
}
