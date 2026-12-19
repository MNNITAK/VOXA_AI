import { SignUp } from "@clerk/nextjs";

import { AuthPage } from "@/components/auth/AuthPage";

export default function SignUpPage() {
  return (
    <AuthPage>
      <SignUp />
    </AuthPage>
  );
}
