import type { CSSProperties } from 'react';

const paths = {
  grid: 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
  book: 'M3 5.5c3.3-1.5 6.1-1.2 9 .8 2.9-2 5.7-2.3 9-.8V19c-3.3-1.5-6.1-1.2-9 .8-2.9-2-5.7-2.3-9-.8z M12 6.3v13.4',
  stack: 'm12 3 9 5-9 5-9-5z M3 12l9 5 9-5 M3 16l9 5 9-5',
  plus: 'M12 5v14 M5 12h14',
  right: 'm9 5 7 7-7 7',
  back: 'M19 12H5m6-6-6 6 6 6',
  settings: 'm10 3-.7 2.5-2 .9L5 5.5 3 9l1.8 1.7v2.6L3 15l2 3.5 2.3-.9 2 .9L10 21h4l.7-2.5 2-.9 2.3.9 2-3.5-1.8-1.7v-2.6L21 9l-2-3.5-2.3.9-2-.9L14 3z M15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0',
  arrow: 'M5 12h14 m-6-6 6 6-6 6',
  chat: 'M4 5h16v11H9l-5 4z',
  file: 'M6 3h8l4 4v14H6z M14 3v5h4 M9 12h6 M9 16h6',
  notes: 'M5 3h14v18H5z M8 8h8 M8 12h8 M8 16h5',
  upload: 'M12 16V4 m-5 5 5-5 5 5 M4 16v4h16v-4',
  download: 'M12 4v12 m-5-5 5 5 5-5 M4 17v3h16v-3',
  link: 'M14 4h6v6 M20 4l-9 9 M10 6H5v13h13v-5',
  send: 'm3 11 18-7-6 17-4-7z M11 14 21 4',
  folder: 'M3 6h7l2 3h9v11H3z',
  target: 'M20 12a8 8 0 1 1-8-8 M16 12a4 4 0 1 1-4-4 M12 12l7-7',
  close: 'M6 6l12 12 M18 6 6 18',
};
export function Icon({
  name,
  size = 18,
  style,
}: {
  name: keyof typeof paths;
  size?: number;
  style?: CSSProperties;
}) {
  return (
    <svg
      aria-hidden="true"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.65"
      strokeLinecap="round"
      strokeLinejoin="round"
      style={style}
    >
      <path d={paths[name]} />
    </svg>
  );
}
