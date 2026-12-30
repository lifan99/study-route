import type { CSSProperties } from 'react';

const paths = {
  copy: 'M9 9h11v12H9z M15 6V3H4v12h2',
  diagram: 'M9 3h6v5H9z M12 8v4 M5 16v-4h14v4 M2 16h6v5H2z M16 16h6v5h-6z',
  audio: 'M4 16v-5a8 8 0 0 1 16 0v5 M4 13h4v7H6a2 2 0 0 1-2-2z M20 13h-4v7h2a2 2 0 0 0 2-2z',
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
  menu: 'M4 4h16v16H4z M10 4v16',
  library: 'M4 4v16 M8 4v16 M12 6v14 m3-16 5 16',
  route: 'M3 7a3 3 0 1 0 6 0 3 3 0 1 0-6 0 M9 7h8a2.5 2.5 0 0 1 0 5H7a2.5 2.5 0 0 0 0 5h8 m0 0a3 3 0 1 0 6 0 3 3 0 1 0-6 0',
  calendar: 'M4 5h16v16H4z M4 10h16 M8 3v4 M16 3v4 m-8 7h1 m3 0h1 m3 0h1 m-9 3h1 m3 0h1',
  list: 'M3 6l2 2 3-4 m3 2h10 M3 13l2 2 3-4 m3 2h10 M4 20h2 m5 0h10',
  web: 'M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0 M2 12h20 M12 2q-9 10 0 20 9-10 0-20',
  tune: 'M3 7h4 m4 0h10 M3 17h10 m4 0h4 M7 7a2 2 0 1 0 4 0 2 2 0 1 0-4 0 m6 10a2 2 0 1 0 4 0 2 2 0 1 0-4 0',
  info: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 11v5 m0-9v.5',
  down: 'M6 9l6 6 6-6',
  up: 'M12 20V4 m-7 7 7-7 7 7',
  bulb: 'M8 16c0-3-3-3-3-7a7 7 0 1 1 14 0c0 4-3 4-3 7 Z M9 20h6',
  check: 'M4 12l5 5L20 6',
  clock: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 6v6l4 2',
  shield: 'M12 3l-8 3v6c0 5 5 8 8 9 3-1 8-4 8-9V6Z m-4 9l3 3l5-6',
  panel: 'M4 4h16v16H4z M10 4v16',
  note: 'M13 4H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h13a2 2 0 0 0 2-2v-7 M18 3l3 3-10 10-4 1 1-4Z',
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
