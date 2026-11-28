import { AuthForms } from "@/components/enigma/auth-forms";

/** Public self-service sign-up (email/password, Google, GitHub). A new account only ever gets its own empty workspace. */
export default function SignUpPage() {
  return <AuthForms mode="sign-up" />;
}
