import { NextResponse } from "next/server";

// Voice cloning is disabled until the worker implements it (roadmap P3.6).
// The previous handler posted to a worker endpoint that does not exist, after
// uploading the sample and creating a voice_clones row that never completed.
export async function POST() {
  return NextResponse.json(
    { error: "Voice cloning is not available yet." },
    { status: 503 }
  );
}
