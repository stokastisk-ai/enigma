"use client";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { LinkedProviders } from "@/components/enigma/auth-forms";

export default function AccountSettings() {
  return (
    <div className="flex flex-col gap-4">
      <h1 className="text-lg font-semibold">Account</h1>
      <Card className="max-w-2xl">
        <CardHeader>
          <CardTitle>Sign-in methods</CardTitle>
          <CardDescription>Link Google or GitHub to this account so you can sign in either way. Linking requires this signed-in session, so nobody can attach a provider to an account they do not control.</CardDescription>
        </CardHeader>
        <CardContent><LinkedProviders /></CardContent>
      </Card>
    </div>
  );
}
