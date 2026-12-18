export function SectionTabs({label, items, current}: {
  label: string;
  items: readonly {label: string; href: string}[];
  current: string;
}): React.JSX.Element {
  return <nav className="section-tabs" aria-label={label}>
    {items.map(item => <a key={item.href} href={item.href}
      aria-current={item.href === current ? 'page' : undefined}>{item.label}</a>)}
  </nav>;
}
