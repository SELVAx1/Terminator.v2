interface PlatformLogoProps {
  platform: string;
  size?: number;
}

function normalizePlatform(raw: string): 'x' | 'instagram' | 'facebook' | 'reddit' | null {
  const key = raw.trim().toLowerCase();
  if (key === 'x' || key.includes('twitter') || key === 'x.com') return 'x';
  if (key.includes('instagram') || key === 'ig') return 'instagram';
  if (key.includes('facebook') || key === 'fb') return 'facebook';
  if (key.includes('reddit')) return 'reddit';
  return null;
}

export function PlatformLogo({ platform, size = 18 }: PlatformLogoProps) {
  const kind = normalizePlatform(platform);
  if (!kind) return null;

  if (kind === 'x') {
    return (
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="none"
        aria-hidden="true"
        className="platform-logo"
      >
        <rect width="24" height="24" rx="5" fill="#000000" stroke="rgba(255,255,255,0.2)" strokeWidth="1" />
        <path
          d="M16.99 5.5h2.25l-4.92 5.62 5.79 7.65h-4.53l-3.55-4.64-4.06 4.64H5.72l5.26-6.01L5.43 5.5h4.65l3.21 4.24 3.7-4.24Zm-.79 11.92h1.25L9.4 6.77H8.06l8.14 10.65Z"
          fill="#ffffff"
        />
      </svg>
    );
  }

  if (kind === 'instagram') {
    const gradId = `ig-grad-${size}`;
    return (
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="none"
        aria-hidden="true"
        className="platform-logo"
      >
        <defs>
          <radialGradient id={gradId} cx="30%" cy="107%" r="150%">
            <stop offset="0%" stopColor="#fdf497" />
            <stop offset="5%" stopColor="#fdf497" />
            <stop offset="45%" stopColor="#fd5949" />
            <stop offset="60%" stopColor="#d6249f" />
            <stop offset="90%" stopColor="#285aeb" />
          </radialGradient>
        </defs>
        <rect width="24" height="24" rx="6" fill={`url(#${gradId})`} />
        <rect x="4.5" y="4.5" width="15" height="15" rx="4.2" stroke="#fff" strokeWidth="1.7" />
        <circle cx="12" cy="12" r="3.4" stroke="#fff" strokeWidth="1.7" />
        <circle cx="16.4" cy="7.6" r="1" fill="#fff" />
      </svg>
    );
  }

  if (kind === 'facebook') {
    return (
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="none"
        aria-hidden="true"
        className="platform-logo"
      >
        <circle cx="12" cy="12" r="11" fill="#1877F2" />
        <path
          d="M15.65 12.66l.44-2.86h-2.74V7.95c0-.78.38-1.55 1.61-1.55h1.25V3.97s-1.13-.19-2.22-.19c-2.26 0-3.74 1.37-3.74 3.85v2.17H7.74v2.86h2.51v6.92a10.2 10.2 0 0 0 3.1 0v-6.92h2.3Z"
          fill="#ffffff"
        />
      </svg>
    );
  }

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
      className="platform-logo"
    >
      <circle cx="12" cy="12" r="11" fill="#FF4500" />
      <path
        d="M18.2 12.2a1.6 1.6 0 0 0-2.71-1.14 7.7 7.7 0 0 0-3.2-.8l.55-2.59 1.79.38a1.15 1.15 0 1 0 .14-.69l-2.06-.44a.36.36 0 0 0-.42.27l-.62 2.91a7.7 7.7 0 0 0-3.26.8A1.6 1.6 0 1 0 6.64 13.7a2.9 2.9 0 0 0-.04.48c0 2.45 2.86 4.44 6.4 4.44s6.4-1.99 6.4-4.44c0-.16-.01-.32-.04-.47a1.6 1.6 0 0 0 .84-1.51Z"
        fill="#ffffff"
      />
      <circle cx="9.6" cy="13.2" r="1.05" fill="#FF4500" />
      <circle cx="14.4" cy="13.2" r="1.05" fill="#FF4500" />
      <path
        d="M9.5 15.8c.72.72 1.98.78 2.5.78s1.78-.06 2.5-.78"
        stroke="#FF4500"
        strokeWidth="0.9"
        strokeLinecap="round"
        fill="none"
      />
    </svg>
  );
}
