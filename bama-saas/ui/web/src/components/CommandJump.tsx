/**
 * Global ⌘K / Ctrl+K Spotlight jump palette.
 *
 * Uses the already-cached `/api/models/` endpoint (45-min Redis TTL) so typing
 * any Persian or Latin model name jumps straight to its price page, alongside
 * one-tap shortcuts to Budget Search, Deals, Cars, Saved, and Alerts.
 */
import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { Bell, Bookmark, Car, Search, Sparkles, Tag, Wallet } from "lucide-react";
import { api } from "@/api";
import { qs } from "@/filters";
import { num } from "@/format";
import { Fa } from "@/ui";
import { normalizePersianInput, type ModelRow } from "@/components/ModelCombobox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
} from "@/components/ui/command";

const QUICK_LINKS = [
  { to: "/price?mode=budget", label: "جستجو با بودجه‌ی من", hint: "سقف قیمت", Icon: Wallet },
  { to: "/cars?deals=1", label: "بهترین خریدهای تازه", hint: "زیر قیمت بازار", Icon: Sparkles },
  { to: "/cars", label: "همه آگهی‌های خودرو", hint: "فیلتر و مقایسه", Icon: Car },
  { to: "/price", label: "بررسی قیمت یک مدل", hint: "نمودار و همتایان", Icon: Tag },
  { to: "/mine", label: "آگهی‌های ذخیره‌شده", hint: "فهرست من", Icon: Bookmark },
  { to: "/mine?tab=alerts", label: "هشدارهای قیمت", hint: "اعلان خودکار", Icon: Bell },
];

export function CommandJump() {
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const [term, setTerm] = useState("");
  const navigate = useNavigate();

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setOpen((v) => !v);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  useEffect(() => {
    const id = setTimeout(() => setTerm(normalizePersianInput(draft)), 180);
    return () => clearTimeout(id);
  }, [draft]);

  const models = useQuery({
    queryKey: ["command-jump-models", term],
    enabled: open,
    staleTime: 60_000,
    queryFn: ({ signal }) => api.get<ModelRow[]>(`/api/models/${qs({ q: term })}`, signal),
  });

  const go = (to: string) => {
    setOpen(false);
    setDraft("");
    navigate(to);
  };

  const rows = (models.data ?? []).slice(0, 8);
  const filteredQuick = term
    ? QUICK_LINKS.filter((q) => normalizePersianInput(q.label + " " + q.hint).includes(term))
    : QUICK_LINKS;

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        aria-label="جستجوی سریع خودرو و صفحات"
        className={
          "border-border bg-panel-2/75 text-muted-foreground hover:border-ring hover:text-foreground " +
          "inline-flex h-9 items-center gap-2 rounded-xl border px-2.5 text-[12.5px] transition-colors sm:px-3"
        }
      >
        <Search className="size-3.5 shrink-0" />
        <span className="hidden md:inline">جستجوی سریع…</span>
        <kbd
          dir="ltr"
          className={
            "border-border bg-panel text-muted-foreground hidden rounded border px-1.5 py-0.5 " +
            "font-mono text-[10px] font-medium md:inline-block"
          }
        >
          ⌘K
        </kbd>
      </button>

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogHeader className="sr-only">
          <DialogTitle>جستجوی سریع</DialogTitle>
          <DialogDescription>نام مدل خودرو را بنویسید یا به یکی از بخش‌ها بروید.</DialogDescription>
        </DialogHeader>
        <DialogContent className="overflow-hidden p-0 sm:max-w-lg" showCloseButton={false}>
          <Command
            shouldFilter={false}
            className="**:data-[slot=command-input-wrapper]:h-12 [&_[cmdk-group-heading]]:px-3 [&_[cmdk-group-heading]]:font-medium [&_[cmdk-group-heading]]:text-muted-foreground [&_[cmdk-group]]:px-2 [&_[cmdk-item]]:px-3 [&_[cmdk-item]]:py-2.5"
          >
            <CommandInput
              value={draft}
              onValueChange={setDraft}
              placeholder="نام مدل را بنویسید (مثلاً ۲۰۷، دنا، تارا)…"
            />
            <CommandList className="max-h-[360px]">
              {!models.isLoading && rows.length === 0 && filteredQuick.length === 0 && (
                <CommandEmpty>نتیجه‌ای پیدا نشد.</CommandEmpty>
              )}

              {rows.length > 0 && (
                <CommandGroup heading={term ? "مدل‌های منطبق" : "پرتکرارترین مدل‌ها"}>
                  {rows.map((m) => (
                    <CommandItem
                      key={m.id}
                      value={`model-${m.id}`}
                      onSelect={() => go(`/price?model=${m.id}`)}
                      className="justify-between"
                    >
                      <span className="flex min-w-0 items-center gap-2">
                        <Car className="size-4 shrink-0 text-muted-foreground" />
                        <span className="truncate font-medium">
                          <Fa>{m.name_fa}</Fa>
                        </span>
                        <span className="text-muted-foreground text-xs">
                          <Fa>{m.brand_name}</Fa>
                        </span>
                      </span>
                      <span className="text-muted-foreground shrink-0 font-mono text-xs">
                        {num(m.ad_count)} آگهی
                      </span>
                    </CommandItem>
                  ))}
                </CommandGroup>
              )}

              {rows.length > 0 && filteredQuick.length > 0 && <CommandSeparator />}

              {filteredQuick.length > 0 && (
                <CommandGroup heading="دسترسی سریع">
                  {filteredQuick.map(({ to, label, hint, Icon }) => (
                    <CommandItem
                      key={to}
                      value={to}
                      onSelect={() => go(to)}
                      className="justify-between"
                    >
                      <span className="flex items-center gap-2">
                        <Icon className="size-4 shrink-0 text-muted-foreground" />
                        <span>{label}</span>
                      </span>
                      <span className="text-muted-foreground text-xs">{hint}</span>
                    </CommandItem>
                  ))}
                </CommandGroup>
              )}
            </CommandList>
          </Command>
        </DialogContent>
      </Dialog>
    </>
  );
}
