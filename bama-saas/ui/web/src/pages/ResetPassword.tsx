/**
 * Password reset by email: ask for a link, then choose a new password with it.
 *
 * One route for both halves. The mailed link carries its token in the fragment,
 * which the browser never sends, so it stays out of server logs.
 */
import { useState, type FormEvent, type ReactNode } from "react";
import { Link, useLocation } from "react-router-dom";
import { ApiError, api } from "../api";
import { useAuth } from "../auth";
import {
  AuthLayout,
  EMAIL_RE,
  EmailField,
  FormError,
  PasswordField,
  Requirements,
  passwordChecks,
} from "@/components/AuthLayout";

const TOO_MANY = "تلاش بیش از حد. یک دقیقه صبر کنید و دوباره تلاش کنید.";
const FAILED = "انجام نشد. کمی بعد دوباره تلاش کنید.";

export function ResetPassword() {
  const { resetEnabled } = useAuth();
  const link = new URLSearchParams(useLocation().hash.slice(1));
  const uid = link.get("uid");
  const token = link.get("token");

  if (!resetEnabled) {
    return (
      <Shell heading="بازیابی گذرواژه هنوز فعال نیست"
             intro="ارسال ایمیل در این سایت هنوز راه‌اندازی نشده است، پس نمی‌توانیم پیوند بازیابی بفرستیم. هیچ ایمیلی فرستاده نشد." />
    );
  }
  return uid && token ? <ChooseForm key={token} uid={uid} token={token} /> : <AskForm />;
}

function Shell({ heading, intro, children }: {
  heading: string; intro: string; children?: ReactNode;
}) {
  return (
    <AuthLayout
      eyebrow="بازیابی گذرواژه"
      heading={heading}
      intro={intro}
      // A full page load, not a <Link>: a reset ends this browser's session on
      // the server, and only a fresh start asks who is signed in now.
      footer={<a href="/login">بازگشت به ورود</a>}
    >
      {children}
    </AuthLayout>
  );
}

function AskForm() {
  const [email, setEmail] = useState("");
  const [touched, setTouched] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sent, setSent] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const valid = EMAIL_RE.test(email.trim());

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (!valid || submitting) return;
    setError(null);
    setSubmitting(true);
    try {
      await api.post("/api/auth/password-reset/", { email: email.trim() });
      setSent(true);
    } catch (err) {
      const status = err instanceof ApiError ? err.status : 0;
      setError(status === 429 ? TOO_MANY
        : status === 400 ? "یک نشانی ایمیل معتبر وارد کنید" : FAILED);
    } finally {
      setSubmitting(false);
    }
  }

  if (sent) {
    return (
      <Shell heading="ایمیل خود را ببینید"
             intro="اگر حسابی با این نشانی وجود داشته باشد، پیوند بازیابی تا چند دقیقه دیگر می‌رسد. پوشه هرزنامه را هم ببینید. پیوند تا یک ساعت کار می‌کند." />
    );
  }
  return (
    <Shell heading="گذرواژه را فراموش کرده‌اید؟"
           intro="نشانی ایمیل حساب خود را بنویسید تا پیوند انتخاب گذرواژه جدید را بفرستیم.">
      <form className="auth-form" onSubmit={onSubmit} noValidate>
        <FormError message={error} />
        <EmailField
          value={email}
          onChange={(v) => { setError(null); setEmail(v); }}
          onBlur={() => setTouched(true)}
          touched={touched}
          hint={email && !valid ? { text: "یک نشانی ایمیل معتبر وارد کنید", tone: "down" } : null}
        />
        <button className="primary auth-submit" type="submit" disabled={!valid || submitting}>
          {submitting ? "در حال ارسال…" : "ارسال پیوند"}
        </button>
      </form>
    </Shell>
  );
}

function ChooseForm({ uid, token }: { uid: string; token: string }) {
  const [password, setPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [show, setShow] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [state, setState] = useState<"form" | "dead" | "done">("form");
  const [submitting, setSubmitting] = useState(false);

  const checks = passwordChecks(password);
  const matches = Boolean(password) && password === confirmation;
  const ready = checks.every((c) => c.ok) && matches;

  function edit(set: (value: string) => void) {
    return (value: string) => {
      setError(null);
      set(value);
    };
  }

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (!ready || submitting) return;
    setError(null);
    setSubmitting(true);
    try {
      await api.post("/api/auth/password-reset/confirm/", { uid, token, new_password: password });
      setState("done");
    } catch (err) {
      const body = err instanceof ApiError && err.status === 400
        ? (err.body as { new_password?: string[] } | undefined) : undefined;
      if (body?.new_password) {
        setError("گذرواژه جدید پذیرفته نشد. گذرواژه‌ای انتخاب کنید که حدس زدنش سخت‌تر باشد.");
      } else if (body) setState("dead");
      else setError(err instanceof ApiError && err.status === 429 ? TOO_MANY : FAILED);
    } finally {
      setSubmitting(false);
    }
  }

  if (state === "done") {
    return (
      <Shell heading="گذرواژه عوض شد"
             intro="همه دستگاه‌ها از حساب خارج شدند. حالا با گذرواژه جدید وارد شوید." />
    );
  }
  if (state === "dead") {
    return (
      <Shell heading="این پیوند دیگر کار نمی‌کند"
             intro="هر پیوند تا یک ساعت و فقط یک بار کار می‌کند.">
        <Link to="/reset-password" className="auth-inline-link">پیوند تازه بگیرید</Link>
      </Shell>
    );
  }
  return (
    <Shell heading="گذرواژه جدید انتخاب کنید"
           intro="پس از ذخیره، همه دستگاه‌ها از حساب خارج می‌شوند.">
      <form className="auth-form" onSubmit={onSubmit} noValidate>
        <FormError message={error} />
        <PasswordField
          id="reset-new" label="گذرواژه جدید" value={password} onChange={edit(setPassword)}
          show={show} onToggle={() => setShow((v) => !v)} autoComplete="new-password"
          placeholder="یک گذرواژه انتخاب کنید" describedBy="reset-requirements"
        />
        <Requirements checks={checks} id="reset-requirements" />
        <PasswordField
          id="reset-confirm" label="تکرار گذرواژه جدید" value={confirmation}
          onChange={edit(setConfirmation)} show={show} onToggle={() => setShow((v) => !v)}
          autoComplete="new-password" placeholder="گذرواژه را دوباره وارد کنید"
          invalid={Boolean(confirmation) && !matches} describedBy="reset-confirm-hint"
        />
        {confirmation && !matches && (
          <small id="reset-confirm-hint" className="down auth-inline-hint">گذرواژه‌ها یکسان نیستند</small>
        )}
        <button className="primary auth-submit" type="submit" disabled={!ready || submitting}>
          {submitting ? "در حال ذخیره…" : "ذخیره گذرواژه"}
        </button>
      </form>
    </Shell>
  );
}
