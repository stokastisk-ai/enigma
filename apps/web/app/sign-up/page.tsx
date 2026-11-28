import { RequestAccess } from "@/components/enigma/auth-forms";

/** Private beta: no self-service sign-up page (and Firestore rules deny every account that the administrator has not approved). */
export default function SignUpPage() {
  return <RequestAccess />;
}
