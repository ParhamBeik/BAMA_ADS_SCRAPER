import { useState, type FormEvent } from "react";
import { ArrowRight } from "lucide-react";
import { Link } from "react-router-dom";
import { useAuth } from "../auth";
import { currentIntent } from "../intent";
import { PhoneEntry } from "@/components/PhoneCode";
import { AuthLayout, EMAIL_RE, EmailField, FormError, PasswordField } from "@/components/AuthLayout";

export function Login() {
  const { login, phoneEnabled } = useAuth();
  const [byEmail, setByEmail] = useState(false);
  const [email, setEmail] = useState("");
  const [emailTouched, setEmailTouched] = useState(false);
  const [password, setPassword] = useState("");
  const [show, setShow] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const emailValid = EMAIL_RE.test(email.trim());
  // Deliberately not checking the password against the signup rules here: an
  // account created before the rules changed must still be able to log in.
  const ready = emailValid && Boolean(password);

  // A rejection is about the credentials that were sent, so it stops being true
  // the moment one of them changes. Without this, «ایمیل یا گذرواژه نادرست است.»
  // sat above a corrected address until the next submit — and `onSubmit` returns
  // early while the form is incomplete, so retyping the password alone never
  // cleared it.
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
      await login(email.trim(), password);
    } catch (err) {
      setError(err instanceof Error ? err.message : "خطایی رخ داد. دوباره تلاش کنید.");
      setPassword("");
    } finally {
      setSubmitting(false);
    }
  }

  const usePhone = phoneEnabled && !byEmail;

  return (
    <AuthLayout
      eyebrow="خوش آمدید"
      heading="به حساب خود وارد شوید"
      intro={currentIntent()?.reason ?? "از همان‌جا که رها کردید ادامه دهید: معامله‌ها، خودروهایی که دنبال می‌کنید و آگهی‌های ذخیره‌شده."}
      footer={
        <>
          تازه به بازار خودرو باما آمده‌اید؟ <Link to="/signup">حساب بسازید</Link>
        </>
      }
    >
      {usePhone ? <PhoneEntry action="ورود" onEmail={() => setByEmail(true)} /> : (
      <form className="auth-form" onSubmit={onSubmit} noValidate>
        <FormError message={error} />

        <EmailField
          value={email}
          onChange={edit(setEmail)}
          onBlur={() => setEmailTouched(true)}
          touched={emailTouched}
          hint={
            email && !emailValid
              ? { text: "یک نشانی ایمیل معتبر وارد کنید", tone: "down" }
              : null
          }
        />

        <PasswordField
          id="auth-password"
          label="گذرواژه"
          value={password}
          onChange={edit(setPassword)}
          show={show}
          onToggle={() => setShow((v) => !v)}
          autoComplete="current-password"
          placeholder="گذرواژه خود را وارد کنید"
        />

        <Link to="/reset-password" className="auth-inline-link">گذرواژه را فراموش کرده‌اید؟</Link>

        <button className="primary auth-submit" type="submit" disabled={!ready || submitting}>
          {submitting ? "در حال ورود…" : "ورود"}
          {!submitting && <ArrowRight size={17} />}
        </button>
        {phoneEnabled && (
          <button type="button" className="auth-other" onClick={() => setByEmail(false)}>
            ورود با کد پیامکی
          </button>
        )}
      </form>
      )}
    </AuthLayout>
  );
}
