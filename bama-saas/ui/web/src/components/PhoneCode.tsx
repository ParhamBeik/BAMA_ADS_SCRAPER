/**
 * Proving a mobile number with a one-time code: ask for it, type it, ask again.
 *
 * Used by sign-in, sign-up and "add a number" on the account page, which differ
 * only in the two calls they make.
 */
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { FormError } from "./AuthLayout";
import { api } from "../api";
import { useAuth } from "../auth";
import { faName } from "../format";
import { CODE_LENGTH, isMobile, onlyDigits, phoneErrorText, phoneReason, showPhone } from "../phone";

export interface CodeSent {
  resend_in: number;
}

/** Seconds left until `until`, redrawn once a second while there are any. */
function useCountdown(until: number): number {
  const [now, setNow] = useState(Date.now);
  const left = Math.max(0, Math.ceil((until - now) / 1000));
  const running = left > 0;
  useEffect(() => {
    setNow(Date.now());
    if (!running) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [until, running]);
  return left;
}

export function PhoneCode({ id, action, send, check, ready = true, own, children }: {
  id: string;
  /** What the last button does: «ورود», «ثبت شماره». */
  action: string;
  send: (phone: string) => Promise<CodeSent>;
  check: (phone: string, code: string) => Promise<void>;
  /** False holds both steps back until the caller's own fields are filled in. */
  ready?: boolean;
  /**
   * The account's own number, masked. Nothing is typed or changed then, and the
   * full code does not send itself: this is the form that deletes an account.
   */
  own?: string;
  children?: ReactNode;
}) {
  const [phone, setPhone] = useState("");
  const [sent, setSent] = useState(false);
  const [code, setCode] = useState("");
  const [until, setUntil] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const working = useRef(false);
  const codeInput = useRef<HTMLInputElement>(null);
  const left = useCountdown(until);

  async function run(job: () => Promise<void>) {
    if (working.current) return;
    working.current = true;
    setBusy(true);
    setError(null);
    try {
      await job();
    } catch (err) {
      const reason = phoneReason(err);
      if (reason === "phone_wait") {
        // A code is already on its way, so the next thing to do is type it.
        const { retry_after } = (err as { body: { retry_after?: number } }).body;
        setUntil(Date.now() + (retry_after ?? 60) * 1000);
        setSent(true);
      }
      // After these two the code on screen is dead.
      if (reason === "code_expired" || reason === "code_too_many_tries") setCode("");
      setError(phoneErrorText(err));
    } finally {
      working.current = false;
      setBusy(false);
    }
  }

  const ask = () => run(async () => {
    const { resend_in } = await send(phone);
    setUntil(Date.now() + resend_in * 1000);
    setCode("");
    setSent(true);
    codeInput.current?.focus();
  });
  const submitCode = (value: string) => run(() => check(phone, value));

  function typeCode(value: string) {
    const next = onlyDigits(value).slice(0, CODE_LENGTH);
    setError(null);
    setCode(next);
    // The phone's own "fill in the code" suggestion then needs no second tap.
    if (!own && ready && next.length === CODE_LENGTH && next !== code) void submitCode(next);
  }

  const complete = ready && (sent ? code.length === CODE_LENGTH : Boolean(own) || isMobile(phone));

  function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (complete) void (sent ? submitCode(code) : ask());
  }

  return (
    <form className="auth-form phone-code" onSubmit={onSubmit} noValidate>
      <FormError message={error} />
      {!sent && !own && (
        <label className="auth-field" htmlFor={`${id}-number`}>
          <span>شماره موبایل</span>
          <input
            id={`${id}-number`} type="tel" inputMode="tel" autoComplete="tel" dir="ltr" required
            value={phone} placeholder="۰۹۱۲ ۱۲۳ ۴۵۶۷"
            onChange={(e) => { setError(null); setPhone(e.target.value); }}
          />
        </label>
      )}
      {children}
      {sent && (
        <>
          <p id={`${id}-sent`} className="phone-note">
            کد {faName(CODE_LENGTH)} رقمی به {own ? <bdi dir="ltr">{faName(own)}</bdi> : showPhone(phone)} پیامک شد. آن را اینجا بنویسید.
          </p>
          <label className="auth-field" htmlFor={`${id}-code`}>
            <span>کد پیامک‌شده</span>
            <input
              id={`${id}-code`} ref={codeInput} autoFocus type="text" inputMode="numeric"
              autoComplete="one-time-code" dir="ltr" required className="phone-digits"
              value={code} onChange={(e) => typeCode(e.target.value)}
              aria-invalid={Boolean(error)} aria-describedby={`${id}-sent`}
            />
          </label>
          <div className="phone-again">
            {left > 0
              ? <span>ارسال دوباره تا {faName(left)} ثانیه دیگر</span>
              : <button type="button" onClick={ask} disabled={busy || !ready}>ارسال کد تازه</button>}
            {!own && (
              <button type="button"
                      onClick={() => { setSent(false); setCode(""); setError(null); }}>
                تغییر شماره
              </button>
            )}
          </div>
        </>
      )}
      <button className={`primary auth-submit${own && sent ? " danger-submit" : ""}`} type="submit" disabled={!complete || busy}>
        {busy ? "کمی صبر کنید…" : sent ? action : "ارسال کد"}
      </button>
    </form>
  );
}

/** The phone half of the sign-in and sign-up screens, and the way to the email half. */
export function PhoneEntry({ action, onEmail }: { action: string; onEmail: () => void }) {
  const { phoneLogin } = useAuth();
  return (
    <>
      <PhoneCode id="auth-phone" action={action} check={phoneLogin}
                 send={(phone) => api.post<CodeSent>("/api/auth/phone/code/", { phone })} />
      <p className="phone-note">اگر با این شماره حسابی نباشد، همین‌جا ساخته می‌شود.</p>
      <LegalNote />
      <button type="button" className="auth-other" onClick={onEmail}>
        {action} با ایمیل و گذرواژه
      </button>
    </>
  );
}

/** A new tab, so a half-filled form and the page to return to are both kept. */
export function LegalNote() {
  return (
    <p className="phone-note">
      پیش از ساخت حساب{" "}
      <Link to="/terms" target="_blank">شرایط استفاده<span className="sr-only"> (در زبانه تازه)</span></Link>
      {" "}و{" "}
      <Link to="/privacy" target="_blank">حریم خصوصی<span className="sr-only"> (در زبانه تازه)</span></Link>
      {" "}را بخوانید.
    </p>
  );
}
