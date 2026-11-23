import { cn } from "@/lib/utils";

export function RouteTabs({ label, items }: { label: string; items: { href: string; label: string; active: boolean }[] }) {
  return <nav aria-label={label} className="flex flex-wrap gap-x-2 gap-y-1 border-b border-line">
    {items.map(item => <a key={item.href} href={item.href} aria-current={item.active ? "page" : undefined}
      className={cn("-mb-px inline-flex min-h-9 items-center border-b-2 px-3 text-sm hover:text-ink",
        item.active ? "border-accent font-semibold text-accent" : "border-transparent text-muted")}>
      {item.label}
    </a>)}
  </nav>;
}
