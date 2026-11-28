"use client";
import { ConsoleShell } from "@/components/enigma/console-shell";
import { AuthGate, AuthSignOut } from "@/components/enigma/auth-forms";

export default function ConsoleLayout({ children }: { children: React.ReactNode }) {
  return (
    <AuthGate>
      <ConsoleShell devAuth={false} publicApiUrl="" authSlot={<AuthSignOut />}>{children}</ConsoleShell>
    </AuthGate>
  );
}
