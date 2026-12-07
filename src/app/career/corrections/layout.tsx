import type { Metadata } from "next";

// Absolute: the parent Career layout sets a plain title, which ends the root
// layout's "%s · Lilith OS" template for the segments below it.
export const metadata: Metadata = { title: { absolute: "Corrections · Lilith OS" } };

export default function CorrectionsLayout({ children }: { children: React.ReactNode }) {
  return children;
}
