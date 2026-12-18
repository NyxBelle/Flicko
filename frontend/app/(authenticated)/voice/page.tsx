import { Metadata } from "next";
import { requireUser } from "@/lib/supabase/auth";
import { Mic } from "lucide-react";

export const metadata: Metadata = { title: "Voice Clone" };

// Voice cloning is not wired end to end yet: the worker has no clone endpoint and
// nothing generates a voiceover (roadmap P3.6). Show an honest placeholder instead
// of an upload form that always fails.
export default async function VoicePage() {
  await requireUser();

  return (
    <div className="max-w-2xl mx-auto px-4 sm:px-6 py-10">
      <h1 className="text-2xl font-semibold text-[#F0EEE9] mb-8">Voice Clone</h1>
      <div className="bg-[#141414] border border-[#1F1F1F] rounded-2xl p-10 text-center">
        <div className="w-14 h-14 rounded-xl bg-[#1A1A1A] border border-[#1F1F1F] flex items-center justify-center mx-auto mb-4">
          <Mic size={24} className="text-[#4A4846]" />
        </div>
        <h3 className="font-semibold text-[#F0EEE9] mb-2">Coming soon</h3>
        <p className="text-sm text-[#8A8785] max-w-sm mx-auto">
          Voiceovers in your own cloned voice are not available yet. We&apos;ll let you know when they are.
        </p>
      </div>
    </div>
  );
}
