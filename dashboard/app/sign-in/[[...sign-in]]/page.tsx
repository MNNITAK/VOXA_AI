import { SignIn } from "@clerk/nextjs";

import { AuthPage } from "@/components/auth/AuthPage";

export default function SignInPage() {
  return (
    <AuthPage>
      <SignIn />
    </AuthPage>
  );
}
