import { useEffect, useMemo, useState, type FormEvent } from "react";
import { ArrowRight } from "lucide-react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { useAuth } from "../auth";
import { currentIntent } from "../intent";
import { LegalNote, PhoneEntry } from "@/components/PhoneCode";
import {
  AuthLayout,
  EMAIL_RE,
  EmailField,
  FormError,
  PasswordField,
  Requirements,
  passwordChecks,
  strengthOf,
} from "@/components/AuthLayout";

export function Signup() {
  const { register, phoneEnabled } = useAuth();
  const [byEmail, setByEmail] = useState(false);
  const [email, setEmail] = useState("");
  const [emailTouched, setEmailTouched] = useState(false);
  const [taken, setTaken] = useState<boolean | null>(null);
  const [password, setPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [showConfirmation, setShowConfirmation] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const trimmed = email.trim();
  const emailValid = EMAIL_RE.test(trimmed);
  const checks = useMemo(() => passwordChecks(password), [password]);
  const passwordValid = checks.every((c) => c.ok);
  const matches = Boolean(password) && password === confirmation;
  const ready = emailValid && taken !== true && passwordValid && matches;
  const strength = strengthOf(password, checks);

  // Tell the user the address is taken while they are still on that field,
  // instead of after they have chosen a password and pressed submit. Debounced
  // so it is one request per pause, not one per keystroke. The server still owns
  // the decision — this is a courtesy, and a race here costs a form error.
  useEffect(() => {
    if (!emailValid) {
      setTaken(null);
      return;
    }
    const controller = new AbortController();
    const timer = setTimeout(() => {
      api
        .get<{ available: boolean }>(
          `/api/auth/email-available/?email=${encodeURIComponent(trimmed)}`,
          controller.signal,
        )
        .then((r) => setTaken(!r.available))
        .catch(() => setTaken(null));
    }, 400);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [trimmed, emailValid]);

  // Same reason as the account screen: a server error is about the values that
  // were submitted, so editing any of them retires it. `onSubmit` clears it too,
  // but it returns early while the form is incomplete — so a rejected address
  // stayed on screen next to a corrected one, and next to «گذرواژه‌ها یکسان
  // نیستند», telling the reader two contradictory things about one request.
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
      await register(trimmed, password);
    } catch (err) {
      setError(err instanceof Error ? err.message : "خطایی رخ داد. دوباره تلاش کنید.");
    } finally {
      setSubmitting(false);
    }
  }

  const emailHint = !email
    ? null
    : !emailValid
      ? { text: "یک نشانی ایمیل معتبر وارد کنید", tone: "down" as const }
      : taken === true
        ? { text: "حسابی با این ایمیل از پیش وجود دارد", tone: "down" as const }
        : taken === false
          ? { text: "این ایمیل در دسترس است", tone: "up" as const }
          : null;

  const usePhone = phoneEnabled && !byEmail;

  return (
    <AuthLayout
      eyebrow="آغاز کار با بازار خودرو باما"
      heading="حساب خود را بسازید"
      intro={currentIntent()?.reason ?? "آگهی‌های مهم را ذخیره کنید و همه‌چیز را یکجا در دسترس داشته باشید."}
      footer={
        <>
          از پیش حساب دارید؟ <Link to="/login">وارد شوید</Link>
        </>
      }
    >
      {usePhone ? <PhoneEntry action="ساخت حساب" onEmail={() => setByEmail(true)} /> : (
      <form className="auth-form" onSubmit={onSubmit} noValidate>
        <FormError message={error} />

        <EmailField
          value={email}
          onChange={edit(setEmail)}
          onBlur={() => setEmailTouched(true)}
          touched={emailTouched || Boolean(email)}
          hint={emailHint}
        />

        <PasswordField
          id="auth-password"
          label="گذرواژه"
          value={password}
          onChange={edit(setPassword)}
          show={showPassword}
          onToggle={() => setShowPassword((v) => !v)}
          autoComplete="new-password"
          placeholder="یک گذرواژه انتخاب کنید"
          describedBy="auth-requirements"
          invalid={Boolean(password) && !passwordValid}
        />

        {password && strength && (
          <div className="auth-strength">
            <div className={`auth-strength-bar ${strength.tone}`} style={{ width: `${strength.pct}%` }} />
            <span className={strength.tone}>{strength.label}</span>
          </div>
        )}

        <Requirements checks={checks} id="auth-requirements" />

        <PasswordField
          id="auth-confirm-password"
          label="تکرار گذرواژه"
          value={confirmation}
          onChange={edit(setConfirmation)}
          show={showConfirmation}
          onToggle={() => setShowConfirmation((v) => !v)}
          autoComplete="new-password"
          placeholder="گذرواژه را دوباره وارد کنید"
          invalid={Boolean(confirmation) && !matches}
          describedBy="auth-confirm-hint"
        />
        {confirmation && !matches && (
          <small id="auth-confirm-hint" className="down auth-inline-hint">
            گذرواژه‌ها یکسان نیستند
          </small>
        )}

        <LegalNote />
        <button className="primary auth-submit" type="submit" disabled={!ready || submitting}>
          {submitting ? "در حال ساخت حساب…" : "ساخت حساب"}
          {!submitting && <ArrowRight size={17} />}
        </button>
        {phoneEnabled && (
          <button type="button" className="auth-other" onClick={() => setByEmail(false)}>
            ساخت حساب با کد پیامکی
          </button>
        )}
      </form>
      )}
    </AuthLayout>
  );
}
