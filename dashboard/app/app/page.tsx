/** Where the Android app starts: the assistant when signed in, otherwise a welcome screen. */

import { auth } from "@clerk/nextjs/server";
import { redirect } from "next/navigation";

import { AppWelcome } from "@/components/native/AppWelcome";
import { authRequired } from "@/lib/server/access";

export const dynamic = "force-dynamic";

export default async function AppStart() {
  if (!authRequired || (await auth()).userId) redirect("/personal");
  return <AppWelcome />;
}
