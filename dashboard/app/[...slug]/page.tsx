/**
 * Pages in the navigation that are not built yet.
 *
 * A real `app/<href>/page.tsx` wins over this catch-all, so a workstream ships
 * its page by adding the file. Anything not in the navigation is a 404.
 */

import { notFound } from "next/navigation";

import { ComingSoon } from "@/components/ComingSoon";
import { plannedItem } from "@/lib/nav";

export default async function PlannedPage({ params }: { params: Promise<{ slug: string[] }> }) {
  const { slug } = await params;
  const item = plannedItem(`/${slug.join("/")}`);
  if (!item) notFound();
  return <ComingSoon id={item.id} />;
}
