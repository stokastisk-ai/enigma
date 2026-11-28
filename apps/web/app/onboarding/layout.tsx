"use client";
import { AuthGate } from "@/components/enigma/auth-forms";

export default function OnboardingLayout({ children }: { children: React.ReactNode }) {
  return <AuthGate>{children}</AuthGate>;
}
