/**
 * The one piece of chrome.
 *
 * This replaces a 232px sidebar plus a title bar that between them carried the
 * brand, six links, a logout button and a page title nobody needed told twice.
 * Navigation, theme and account all live here, and the content below gets the
 * full width back.
 *
 * It reads as *floating* rather than as a header band: inset from the viewport
 * edges, rounded, translucent with a backdrop blur, so the page scrolls visibly
 * underneath it instead of disappearing behind a solid strip.
 *
 * On a phone it is a brand bar only — the destinations move to the bottom tab
 * row (see styles.css), which is the pattern every native app has already
 * trained people on, and which does not clip five Persian labels mid-word the
 * way a scrolling top strip does.
 */
import { NavLink, useNavigate } from "react-router-dom";
import { Activity, Car, House, LogOut, Moon, Sun, MonitorCog, Tag, User } from "lucide-react";
import { useAuth } from "@/auth";
import { faName } from "@/format";
import { useTheme, type ThemeChoice } from "@/theme";
import { BrandMark } from "@/ui";
import { useUnreadAlerts } from "@/alerts";
import { useAskAccount } from "@/intent";
import { CommandJump } from "@/components/CommandJump";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuLabel,
  DropdownMenuSeparator, DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";

/**
 * Four tabs: the market at a glance, a car's price, the cars themselves, and
 * everything personal. Each used to be one or more of seven screens; the old
 * addresses redirect (see `Moved` in App).
 */
export const NAV = [
  { to: "/", label: "خانه", icon: House, end: true },
  { to: "/price", label: "قیمت", icon: Tag, end: false },
  { to: "/cars", label: "خودروها", icon: Car, end: false },
  { to: "/mine", label: "من", icon: User, end: false },
];

/** Unread alerts, shown on the "mine" tab wherever it is drawn. */
function UnreadBadge() {
  const count = useUnreadAlerts().data?.unread ?? 0;
  if (!count) return null;
  return (
    <span
      aria-label={`${count} هشدار خوانده‌نشده`}
      className={
        "bg-primary text-primary-foreground grid min-w-4 place-items-center rounded-full " +
        "px-1 text-[10px] font-bold leading-4"
      }
    >
      {count > 99 ? "99+" : count}
    </span>
  );
}

const THEME_OPTIONS: { value: ThemeChoice; label: string; Icon: typeof Sun }[] = [
  { value: "light", label: "پوسته روشن", Icon: Sun },
  { value: "system", label: "هماهنگ با سیستم", Icon: MonitorCog },
  { value: "dark", label: "پوسته تیره", Icon: Moon },
];

function ThemeToggle({ alwaysShow = false }: { alwaysShow?: boolean }) {
  const { choice, setChoice } = useTheme();
  return (
    <ToggleGroup
      type="single"
      value={choice}
      // A ToggleGroup lets the only selected item be deselected, which would
      // leave the app with no theme at all. Ignoring the empty value keeps the
      // control a three-way choice rather than a set of three checkboxes.
      onValueChange={(next) => next && setChoice(next as ThemeChoice)}
      variant="outline"
      size="sm"
      aria-label="پوسته"
      className={alwaysShow ? "flex" : "hidden sm:flex"}
    >
      {THEME_OPTIONS.map(({ value, label, Icon }) => (
        <ToggleGroupItem key={value} value={value} aria-label={label} title={label}>
          <Icon className="size-4" />
        </ToggleGroupItem>
      ))}
    </ToggleGroup>
  );
}

function AccountMenu() {
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const { choice, setChoice } = useTheme();
  const askAccount = useAskAccount();
  if (!user) {
    return <Button variant="outline" size="sm" onClick={() => askAccount()}>ورود</Button>;
  }

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="outline" size="icon" aria-label="حساب کاربری">
          <User className="size-4" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-56">
        {/* The signed-in identity, which the old shell fetched on every page
            load and then never showed anywhere. */}
        <DropdownMenuLabel className="font-normal">
          <span className="text-muted-foreground text-xs">وارد شده با</span>
          <span dir="ltr" className="block truncate font-mono text-xs">{user.email || faName(user.phone)}</span>
        </DropdownMenuLabel>
        <DropdownMenuSeparator />
        {/* Below sm the toggle group is hidden, so the theme has to be reachable
            from somewhere. Same three choices, as menu items. */}
        <div className="sm:hidden">
          {THEME_OPTIONS.map(({ value, label, Icon }) => (
            <DropdownMenuItem
              key={value}
              onSelect={() => setChoice(value)}
              className={choice === value ? "text-accent-foreground" : undefined}
            >
              <Icon className="size-4" /> {label}
            </DropdownMenuItem>
          ))}
          <DropdownMenuSeparator />
        </div>
        {user.is_staff && (
          <DropdownMenuItem onSelect={() => navigate("/control")}>
            <Activity className="size-4" /> کنترل خزنده
          </DropdownMenuItem>
        )}
        <DropdownMenuItem onSelect={() => logout()}>
          <LogOut className="size-4" /> خروج
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** Brand mark and wordmark, shared by the app header and the signed-out one. */
function Brand() {
  return (
    <NavLink
      to="/"
      className="text-accent-foreground flex flex-none items-center gap-2 font-extrabold tracking-tight hover:opacity-85"
    >
      <BrandMark size={22} />
      <span className="text-[15px]">بازار خودرو باما</span>
    </NavLink>
  );
}

/** The shell for both header variants: the floating pill and what it sits in. */
function HeaderShell({ children }: { children: React.ReactNode }) {
  return (
    <header className="sticky top-0 z-30 px-3 pt-3 pb-1">
      <div
        className={
          "border-border bg-panel/80 mx-auto flex h-14 max-w-[1280px] items-center " +
          "gap-2 rounded-2xl border px-3 shadow-sm backdrop-blur-md sm:px-4"
        }
      >
        {children}
      </div>
    </header>
  );
}

export function AppHeader() {
  return (
    <HeaderShell>
      <Brand />
      <nav aria-label="Main" className="hidden min-w-0 flex-1 items-center gap-1 lg:flex">
        {NAV.map(({ to, label, icon: Icon, end }) => (
          <NavLink
            key={to}
            to={to}
            end={end}
            className={({ isActive }) =>
              "flex items-center gap-2 rounded-lg px-3 py-2 text-[13px] font-medium no-underline " +
              "transition-colors hover:no-underline " +
              (isActive
                ? "bg-accent text-accent-foreground"
                : "text-muted-foreground hover:bg-panel-2 hover:text-foreground")
            }
          >
            <Icon className="size-4" />
            {label}
            {to === "/mine" && <UnreadBadge />}
          </NavLink>
        ))}
      </nav>
      <div className="ms-auto flex flex-none items-center gap-2">
        <CommandJump />
        <ThemeToggle />
        <AccountMenu />
      </div>
    </HeaderShell>
  );
}

/**
 * The same five destinations, as a bottom tab bar, below the width where they
 * fit in the header.
 *
 * Deliberately not a hamburger: these are the product's five surfaces, not a
 * settings tree, and putting them one tap away is worth the strip of screen. The
 * safe-area padding keeps the labels clear of the home indicator on a phone.
 */
export function MobileNav() {
  return (
    <nav
      aria-label="Main"
      className={
        "border-border bg-panel fixed inset-x-0 bottom-0 z-30 flex border-t lg:hidden " +
        "pb-[env(safe-area-inset-bottom)]"
      }
    >
      {NAV.map(({ to, label, icon: Icon, end }) => (
        <NavLink
          key={to}
          to={to}
          end={end}
          className={({ isActive }) =>
            "flex min-h-11 min-w-0 flex-1 flex-col items-center justify-center gap-1 " +
            "px-1 py-1.5 text-[10.5px] no-underline hover:no-underline " +
            (isActive ? "text-accent-foreground" : "text-muted-foreground")
          }
        >
          <span className="relative">
            <Icon className="size-4 flex-none" />
            {to === "/mine" && (
              <span className="absolute -top-2 -end-3"><UnreadBadge /></span>
            )}
          </span>
          <span className="max-w-full truncate">{label}</span>
        </NavLink>
      ))}
    </nav>
  );
}

/**
 * The signed-out chrome.
 *
 * Deliberately not the header bar above: the auth layout already carries the
 * brand twice and fills the viewport, so a third lockup in a full-width strip
 * would both repeat itself and push the form off the screen. This is the
 * controls that were genuinely missing: the theme, the way back to the open
 * pages, and the way across to the other auth route.
 */
export function AuthHeader({
  to,
  label,
}: {
  to: string;
  label: string;
}) {
  return (
    // Only as wide as its buttons: a full-width strip would cover the brand
    // link beneath it on a phone and swallow the tap.
    <div className="absolute end-0 top-0 z-30 flex gap-1 p-3 lg:gap-2 lg:p-4">
      <ThemeToggle alwaysShow />
      {/* On a phone the brand above the form is this link, and there is no room
          beside it for a second one. */}
      <Button asChild variant="ghost" size="sm" className="hidden lg:inline-flex">
        <NavLink to="/">خانه</NavLink>
      </Button>
      <Button asChild variant="outline" size="sm">
        <NavLink to={to}>{label}</NavLink>
      </Button>
    </div>
  );
}
