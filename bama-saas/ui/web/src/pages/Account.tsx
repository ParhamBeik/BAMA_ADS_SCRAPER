/**
 * Account: sign out here or everywhere, the phone number, the password, and
 * deleting the account.
 *
 * A locked-out reader uses /reset-password, which is off until the server has
 * mail settings; until then an operator sets a password in Django admin.
 */
import { useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { useAuth, type AuthUser } from "../auth";
import { ApiError, api } from "../api";
import { faName } from "../format";
import { phoneErrorText } from "../phone";
import { Card, HowWeKnow, humanError } from "../ui";
import { PhoneCode, type CodeSent } from "@/components/PhoneCode";
import {
  FormError,
  PasswordField,
  Requirements,
  passwordChecks,
} from "@/components/AuthLayout";
import { Button } from "../components/ui/button";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "../components/ui/dialog";

function humanPasswordError(err: unknown): string {
  if (!(err instanceof ApiError) || err.status !== 400) {
    if (err instanceof ApiError && err.status === 429) {
      return "تلاش بیش از حد. یک دقیقه صبر کنید و دوباره تلاش کنید.";
    }
    return "تغییر گذرواژه ناموفق بود.";
  }
  const body = err.body as
    | { current_password?: string[]; new_password?: string[]; detail?: string }
    | undefined;
  const current = body?.current_password?.[0];
  const next = body?.new_password?.[0];
  if (current) return "گذرواژه فعلی نادرست است.";
  if (next?.includes("different")) return "گذرواژه جدید باید با گذرواژه فعلی فرق داشته باشد.";
  if (next) return "گذرواژه جدید پذیرفته نشد. شرایط را بررسی کنید.";
  return "لطفاً اطلاعات واردشده را بررسی کنید.";
}

/**
 * Home, with a fresh page load. Clearing the user first would send this private
 * page to the sign-in screen before home had loaded, and a fresh load also
 * leaves nothing of this person in memory.
 */
const goHome = () => window.location.assign("/");

export function Account() {
  const { user, logout, phoneEnabled } = useAuth();
  const navigate = useNavigate();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [showCurrent, setShowCurrent] = useState(false);
  const [showNext, setShowNext] = useState(false);
  const [showConfirm, setShowConfirm] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [killing, setKilling] = useState(false);
  const [killError, setKillError] = useState<string | null>(null);
  const [leaveError, setLeaveError] = useState<string | null>(null);

  const checks = passwordChecks(next);
  const matches = Boolean(next) && next === confirm;
  const ready = Boolean(current) && checks.every((c) => c.ok) && matches && current !== next;

  // The server's verdict is about the values that were submitted, so it stops
  // being true the moment one of them changes. `onSubmit` cleared it, but it
  // returns early while the form is incomplete — so "گذرواژه فعلی نادرست است."
  // stayed on screen next to a corrected current password, and next to
  // "گذرواژه‌ها یکسان نیستند", telling the reader two contradictory things about
  // a request that was never sent.
  function edit(set: (value: string) => void) {
    return (value: string) => {
      setError(null);
      setSaved(false);
      set(value);
    };
  }

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (!ready || submitting) return;
    setError(null);
    setSaved(false);
    setSubmitting(true);
    try {
      await api.post("/api/auth/password/", {
        current_password: current,
        new_password: next,
      });
      setCurrent("");
      setNext("");
      setConfirm("");
      setSaved(true);
    } catch (err) {
      setError(humanPasswordError(err));
    } finally {
      setSubmitting(false);
    }
  }

  async function killSessions() {
    setKilling(true);
    setKillError(null);
    try {
      await api.post("/api/auth/logout-everywhere/");
    } catch (err) {
      // The other devices are still signed in, so this one must not look as if
      // the job was done.
      setKillError(humanError(err));
      return;
    } finally {
      setKilling(false);
    }
    setConfirmOpen(false);
    await logout();
    navigate("/login", { replace: true });
  }

  async function signOut() {
    setLeaveError(null);
    try {
      await api.post("/api/auth/logout/");
      goHome();
    } catch (err) {
      setLeaveError(humanError(err));
    }
  }

  return (
    <div className="grid cols-2">
      <Card title="نشست‌ها">
        <p className="stat-sub" dir="rtl">
          وارد شده با <span dir="ltr" className="font-mono">{user?.email || faName(user?.phone)}</span>
        </p>
        <HowWeKnow label="این دکمه چه می‌کند؟"><p>
          خروج از همه دستگاه‌ها نشست‌های دیگر را می‌بندد. این دستگاه هم خارج
          می‌شود و باید دوباره وارد شوید.
        </p></HowWeKnow>
        <FormError message={leaveError} />
        <div className="account-actions">
          <Button variant="outline" onClick={signOut}>خروج از این دستگاه</Button>
          <Button variant="outline" onClick={() => setConfirmOpen(true)}>
            خروج از همه دستگاه‌ها
          </Button>
        </div>
      </Card>

      {phoneEnabled && <PhoneCard />}

      {/* An account made with a phone code has no password to change. */}
      {user?.email && <Card title="گذرواژه">
        <form className="auth-form" onSubmit={onSubmit} noValidate>
          <FormError message={error} />
          {saved && (
            <p className="up" role="status">گذرواژه به‌روز شد.</p>
          )}
          <PasswordField
            id="account-current"
            label="گذرواژه فعلی"
            value={current}
            onChange={edit(setCurrent)}
            show={showCurrent}
            onToggle={() => setShowCurrent((v) => !v)}
            autoComplete="current-password"
            placeholder="گذرواژه فعلی"
          />
          <PasswordField
            id="account-new"
            label="گذرواژه جدید"
            value={next}
            onChange={edit(setNext)}
            show={showNext}
            onToggle={() => setShowNext((v) => !v)}
            autoComplete="new-password"
            placeholder="گذرواژه جدید"
            describedBy="account-requirements"
            invalid={Boolean(next) && !checks.every((c) => c.ok)}
          />
          {next && <Requirements checks={checks} id="account-requirements" />}
          <PasswordField
            id="account-confirm"
            label="تکرار گذرواژه جدید"
            value={confirm}
            onChange={edit(setConfirm)}
            show={showConfirm}
            onToggle={() => setShowConfirm((v) => !v)}
            autoComplete="new-password"
            placeholder="گذرواژه را دوباره وارد کنید"
            invalid={Boolean(confirm) && !matches}
          />
          {confirm && !matches && (
            <small className="down auth-inline-hint">گذرواژه‌ها یکسان نیستند</small>
          )}
          <Button type="submit" className="min-h-11" disabled={!ready || submitting}>
            {submitting ? "در حال ذخیره…" : "تغییر گذرواژه"}
          </Button>
        </form>
      </Card>}

      <DeleteCard />

      <Dialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>خروج از همه دستگاه‌ها؟</DialogTitle>
            <DialogDescription>
              هر نشست باز — از جمله همین صفحه — بسته می‌شود.
            </DialogDescription>
          </DialogHeader>
          <FormError message={killError} />
          <DialogFooter className="account-actions">
            <Button variant="ghost" onClick={() => setConfirmOpen(false)}>انصراف</Button>
            <Button variant="destructive" onClick={killSessions} disabled={killing}>
              {killing ? "در حال خروج…" : "خروج از همه"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

/** The number that opens this account: add one, or take it off. Both ask for the password. */
function PhoneCard() {
  const { user, setUser } = useAuth();
  const [password, setPassword] = useState("");
  const [show, setShow] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const number = faName(user?.phone);
  if (!user?.email) {
    return (
      <Card title="شماره موبایل">
        <p className="phone-note">
          با شماره <span dir="ltr">{number}</span> وارد می‌شوید. این شماره تنها راه ورود به حساب
          است، پس نمی‌توان آن را برداشت.
        </p>
      </Card>
    );
  }

  const field = (
    <PasswordField
      id="phone-password" label="گذرواژه حساب" value={password}
      onChange={(value) => { setError(null); setPassword(value); }}
      show={show} onToggle={() => setShow((v) => !v)}
      autoComplete="current-password" placeholder="گذرواژه حساب"
    />
  );

  function saved(account: AuthUser) {
    setPassword("");
    setUser(account);
  }

  async function remove(event: FormEvent) {
    event.preventDefault();
    if (!password || busy) return;
    setError(null);
    setBusy(true);
    try {
      saved(await api.del<AuthUser>("/api/auth/phone/link/", { password }));
    } catch (err) {
      setError(phoneErrorText(err));
    } finally {
      setBusy(false);
    }
  }

  if (user.phone) {
    return (
      <Card title="شماره موبایل">
        <form className="auth-form" onSubmit={remove} noValidate>
          <FormError message={error} />
          <p className="phone-note" role="status">
            شماره <span dir="ltr">{number}</span> روی این حساب است و با کد پیامکی هم وارد می‌شوید.
          </p>
          {field}
          <Button type="submit" variant="outline" className="min-h-11" disabled={!password || busy}>
            {busy ? "کمی صبر کنید…" : "برداشتن شماره"}
          </Button>
        </form>
      </Card>
    );
  }
  return (
    <Card title="شماره موبایل">
      <p className="phone-note">شماره‌ای اضافه کنید تا با کد پیامکی هم وارد شوید.</p>
      <PhoneCode
        id="link-phone" action="ثبت شماره" ready={Boolean(password)}
        send={(phone) => api.post<CodeSent>("/api/auth/phone/link/code/", { phone, password })}
        check={async (phone, code) =>
          saved(await api.post<AuthUser>("/api/auth/phone/link/", { phone, sms_code: code }))}
      >
        {field}
      </PhoneCode>
    </Card>
  );
}

/** Delete this account for good, behind a window that lists what goes. */
function DeleteCard() {
  const { user, phoneEnabled } = useAuth();
  const [open, setOpen] = useState(false);
  const [done, setDone] = useState(false);
  const [password, setPassword] = useState("");
  const [show, setShow] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const blocked = user?.is_staff
    ? "حساب مدیر از این صفحه حذف نمی‌شود."
    : !user?.email && !phoneEnabled
      ? "حذف این حساب با کد پیامکی تأیید می‌شود و ارسال کد الان خاموش است."
      : null;

  function change(next: boolean) {
    if (busy) return;
    if (done) return goHome();
    setOpen(next);
    setPassword("");
    setShow(false);
    setError(null);
  }

  async function withPassword(event: FormEvent) {
    event.preventDefault();
    if (!password || busy) return;
    setError(null);
    setBusy(true);
    try {
      await api.del("/api/auth/account/", { password });
      setDone(true);
    } catch (err) {
      setError(err instanceof ApiError && err.status === 429
        ? "تلاش بیش از حد. یک دقیقه صبر کنید و دوباره تلاش کنید." : phoneErrorText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card title="حذف حساب">
      <p className="phone-note">
        {blocked ?? "حساب شما و هرچه در آن ذخیره کرده‌اید برای همیشه پاک می‌شود."}
      </p>
      {!blocked && (
        <div className="account-actions">
          <Button variant="outline" onClick={() => change(true)}>حذف حساب</Button>
        </div>
      )}
      <Dialog open={open} onOpenChange={change}>
        <DialogContent className="account-delete" showCloseButton={false}>
          <DialogHeader>
            <DialogTitle>{done ? "حساب شما حذف شد" : "حساب حذف شود؟"}</DialogTitle>
            <DialogDescription>
              {done
                ? "حساب و همه چیزهایی که ذخیره کرده بودید پاک شد."
                : "این کار همان لحظه انجام می‌شود و برگشت ندارد."}
            </DialogDescription>
          </DialogHeader>
          {done ? (
            <Button className="min-h-11" onClick={() => change(false)}>رفتن به خانه</Button>
          ) : (
            <>
              <div>
                <p>این‌ها پاک می‌شود:</p>
                <ul>
                  <li>{user?.email ? "ایمیل، گذرواژه" : "شماره موبایل"}
                    {user?.email && user.phone ? "، شماره موبایل" : ""} و تاریخ‌های ورود شما</li>
                  <li>آگهی‌های ذخیره‌شده و خودروهایی که دنبال می‌کنید</li>
                  <li>هشدارهایی که ساخته‌اید یا گرفته‌اید</li>
                  <li>ورود شما در همه دستگاه‌ها</li>
                </ul>
                <p>آگهی‌ها و قیمت‌های سایت سر جای خود می‌مانند.</p>
              </div>
              {user?.email ? (
                <form className="auth-form" onSubmit={withPassword} noValidate>
                  <FormError message={error} />
                  <PasswordField
                    id="delete-password" label="گذرواژه حساب" value={password}
                    onChange={(value) => { setError(null); setPassword(value); }}
                    show={show} onToggle={() => setShow((v) => !v)}
                    autoComplete="current-password" placeholder="گذرواژه حساب"
                  />
                  <button type="submit" className="primary auth-submit danger-submit"
                          disabled={!password || busy}>
                    {busy ? "در حال حذف…" : "حذف همیشگی حساب"}
                  </button>
                </form>
              ) : (
                <PhoneCode
                  id="delete" action="حذف همیشگی حساب" own={user?.phone}
                  send={() => api.post<CodeSent>("/api/auth/account/code/")}
                  check={async (_, code) => {
                    await api.del("/api/auth/account/", { sms_code: code });
                    setDone(true);
                  }}
                />
              )}
              <Button variant="ghost" className="min-h-11" onClick={() => change(false)}>
                انصراف
              </Button>
            </>
          )}
        </DialogContent>
      </Dialog>
    </Card>
  );
}
