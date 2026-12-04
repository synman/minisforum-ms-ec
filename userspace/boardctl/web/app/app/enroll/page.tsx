import { Enroll } from "@/components/AuthForms";

export default async function Page({ searchParams }: { searchParams: Promise<{ t?: string | string[] }> }) {
  const { t } = await searchParams;
  return <Enroll token={typeof t === "string" ? t : ""} />;
}
