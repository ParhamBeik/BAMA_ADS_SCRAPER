/** Mobile numbers and the answers of the phone-code addresses. No React. */
import { ApiError } from "./api";
import { faName, latinDigits } from "./format";
import { humanError } from "./ui";

export const CODE_LENGTH = 6;

/** Latin digits only, from Persian, Arabic or a pasted «کد شما: ۱۲۳۴۵۶». */
export const onlyDigits = (text: string) => latinDigits(text).replace(/\D/g, "");

const NATIONAL = /^(?:(?:00)?98)?0?(9\d{9})$/;
export const isMobile = (text: string) => NATIONAL.test(onlyDigits(text));

/** «۰۹۱۲ ۱۲۳ ۴۵۶۷», held left to right inside a Persian sentence. */
export function showPhone(text: string): string {
  const digits = NATIONAL.exec(onlyDigits(text))?.[1];
  return digits
    ? `\u2066${faName(digits.replace(/(\d{3})(\d{3})(\d{4})/, "0$1 $2 $3"))}\u2069` : text;
}

/** Why the server refused: `code_wrong`, `phone_wait` and so on. */
export const phoneReason = (err: unknown) =>
  err instanceof ApiError ? (err.body as { reason?: string } | null)?.reason : undefined;

export function phoneErrorText(err: unknown): string {
  // With a reason, the sentence is the server's own and already Persian.
  if (err instanceof ApiError && phoneReason(err)) return err.detail;
  if (err instanceof ApiError && err.status === 429) {
    return "از این اتصال تلاش‌های زیادی شد. یک ساعت دیگر دوباره تلاش کنید.";
  }
  if (err instanceof ApiError && err.status === 404) {
    return "ورود با شماره موبایل الان فعال نیست.";
  }
  return humanError(err);
}
