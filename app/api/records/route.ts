import { neon } from "@neondatabase/serverless";
import { timingSafeEqual } from "crypto";
import { NextResponse } from "next/server";

export const runtime = "nodejs";

const num = (v: unknown) =>
  typeof v === "number" && Number.isFinite(v) ? v : null;
const str = (v: unknown) => (typeof v === "string" ? v : null);
const validStation = (v: unknown) =>
  typeof v === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(v);

function authorised(req: Request) {
  const expected = process.env.API_KEY ?? "";
  const got = (req.headers.get("authorization") ?? "").replace(/^Bearer /, "");
  const a = Buffer.from(got);
  const b = Buffer.from(expected);
  return expected.length > 0 && a.length === b.length && timingSafeEqual(a, b);
}

export async function POST(req: Request) {
  if (!authorised(req)) {
    return NextResponse.json({ error: "unauthorised" }, { status: 401 });
  }

  const url = process.env.DATABASE_URL;
  if (!url) {
    return NextResponse.json({ error: "server not configured" }, { status: 500 });
  }
  const sql = neon(url);

  let body: unknown;
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "invalid json" }, { status: 400 });
  }

  const records = Array.isArray(body) ? body : [body];
  if (records.length === 0 || records.length > 100) {
    return NextResponse.json({ error: "1-100 records expected" }, { status: 400 });
  }

  for (const r of records) {
    const t = (r as any)?.recorded_at;
    if (typeof t !== "string" || Number.isNaN(Date.parse(t))) {
      return NextResponse.json({ error: "invalid recorded_at" }, { status: 400 });
    }
    const s = (r as any)?.station_id;
    if (s !== undefined && !validStation(s)) {
      return NextResponse.json({ error: "invalid station_id" }, { status: 400 });
    }
  }

  try {
    await sql.transaction(
      records.map((r: any) => sql`
        INSERT INTO sensor_recordsv1
          (station_id, recorded_at, car, motorcycle, bus, truck, bicycle,
           temp_c, humid_percent, wind_avg_ms, wind_max_ms, wind_dir_degree, noise_dba,
           sensor_value_adc, status_code, status)
        VALUES
          (${r.station_id ?? "station_001"}, ${r.recorded_at},
           ${num(r.car)}, ${num(r.motorcycle)}, ${num(r.bus)},
           ${num(r.truck)}, ${num(r.bicycle)},
           ${num(r.temp_c)}, ${num(r.humid_percent)}, ${num(r.wind_avg_ms)},
           ${num(r.wind_max_ms)}, ${num(r.wind_dir_degree)}, ${num(r.noise_dba)},
           ${num(r.sensor_value_adc)}, ${num(r.status_code)}, ${str(r.status)})
        ON CONFLICT (station_id, recorded_at) DO NOTHING
      `)
    );
  } catch (err) {
    console.error(err);
    return NextResponse.json({ error: "database error" }, { status: 500 });
  }

  return NextResponse.json({ ok: true, received: records.length });
}
