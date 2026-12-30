// @ts-expect-error -- the project has no type declarations for Node
import { spawnSync } from "node:child_process";

import { strToU8, zipSync } from "fflate";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CondaFilesFetchError, isNetworkFetchError, listCondaFiles } from "./condaFiles";

// Every archive here is assembled byte by byte, so a test states exactly which
// frame and header layout it covers. listCondaFiles() is the way in: only
// fetch() is replaced, and ZIP, zstd and tar all run for real.

function concat(...parts: Uint8Array[]): Uint8Array {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let cursor = 0;
  for (const p of parts) {
    out.set(p, cursor);
    cursor += p.length;
  }
  return out;
}

// ── tar ─────────────────────────────────────────────────────────────────────

const TAR_END = new Uint8Array(1024);

interface TarOptions {
  type?: string;
  prefix?: string;
  /** Magic and version; POSIX ustar by default. */
  magic?: string;
  /** Raw content of the size field, instead of the payload's real length. */
  sizeField?: string;
}

/** One ustar member: 512-byte header, payload, zero padding to 512. */
function tarMember(name: string, content: string | Uint8Array, opts: TarOptions = {}): Uint8Array {
  const payload = typeof content === "string" ? strToU8(content) : content;
  const header = new Uint8Array(512);
  header.set(strToU8(name), 0);
  header.set(strToU8(opts.sizeField ?? payload.length.toString(8).padStart(11, "0")), 124);
  header.set(strToU8(opts.type ?? "0"), 156);
  header.set(strToU8(opts.magic ?? "ustar\x0000"), 257);
  header.set(strToU8(opts.prefix ?? ""), 345);
  // The checksum counts its own field as spaces.
  header.fill(0x20, 148, 156);
  const sum = header.reduce((n, b) => n + b, 0);
  header.set(strToU8(sum.toString(8).padStart(6, "0") + "\0 "), 148);
  return concat(header, payload, new Uint8Array((512 - (payload.length % 512)) % 512));
}

// ── zstd ────────────────────────────────────────────────────────────────────

const ZSTD_MAGIC = [0x28, 0xb5, 0x2f, 0xfd];
const RAW_BLOCK = 0;
const RLE_BLOCK = 1;
const RESERVED_BLOCK = 3;

function block(type: number, size: number, payload: Uint8Array, last: boolean): Uint8Array {
  const h = (size << 3) | (type << 1) | (last ? 1 : 0);
  return concat(new Uint8Array([h & 0xff, (h >> 8) & 0xff, (h >> 16) & 0xff]), payload);
}

/** Header of a single-segment frame with a 4-byte content size. */
function sizedHeader(contentSize: number): Uint8Array {
  const size = [0, 8, 16, 24].map((shift) => (contentSize >> shift) & 0xff);
  return new Uint8Array([...ZSTD_MAGIC, 0xa0, ...size]);
}

/** Header with a window descriptor (128 KiB) and no content size. */
const UNSIZED_HEADER = new Uint8Array([...ZSTD_MAGIC, 0x00, 0x38]);

/** A frame storing ``data`` uncompressed, one block per ``blockSize`` bytes. */
function frame(data: Uint8Array, { sized = true, blockSize = 4096 } = {}): Uint8Array {
  const blocks: Uint8Array[] = [];
  for (let i = 0; i === 0 || i < data.length; i += blockSize) {
    const chunk = data.subarray(i, i + blockSize);
    blocks.push(block(RAW_BLOCK, chunk.length, chunk, i + blockSize >= data.length));
  }
  return concat(sized ? sizedHeader(data.length) : UNSIZED_HEADER, ...blocks);
}

function skippableFrame(payload: Uint8Array, variant = 0): Uint8Array {
  return concat(
    new Uint8Array([0x50 + variant, 0x2a, 0x4d, 0x18, payload.length, 0, 0, 0]),
    payload,
  );
}

// "alpha beta gamma " x 40 as `zstd` writes it: a compressed block followed by
// a content checksum.
const COMPRESSED_TEXT = "alpha beta gamma ".repeat(40);
const COMPRESSED_FRAME = Uint8Array.from(
  "28b52ffd64a801c5000088616c70686120626574612067616d6d6120010029513597912279c0"
    .match(/../g)!
    .map((byte) => parseInt(byte, 16)),
);

// ── .conda ──────────────────────────────────────────────────────────────────

const PATHS_JSON = JSON.stringify({
  paths: [
    { _path: "lib/a.txt", path_type: "hardlink", sha256: "00ff", size_in_bytes: 12 },
    { _path: "lib/b.txt" },
  ],
  paths_version: 1,
});
const EXPECTED_FILES = [
  { path: "lib/a.txt", size: 12, pathType: "hardlink", sha256: "00ff" },
  { path: "lib/b.txt", size: null, pathType: undefined, sha256: undefined },
];
const PATHS_MEMBER = tarMember("info/paths.json", PATHS_JSON);

/** The outer ZIP around an already compressed info tar. */
function conda(infoTarZst: Uint8Array): Uint8Array {
  return zipSync(
    { "metadata.json": strToU8("{}"), "info-demo-1.0-0.tar.zst": infoTarZst },
    { level: 0 },
  );
}

/** A ZIP64 archive whose only entry says that its sizes are in a ZIP64 extra
 *  field, but has no extra field. */
function zip64WithoutExtraField(): Uint8Array {
  const [entry, end64, locator, end] = [46 + 1, 56, 20, 22].map((n) => new DataView(new ArrayBuffer(n)));
  entry.setUint32(0, 0x02014b50, true);
  entry.setUint32(20, 0xffffffff, true); // compressed size
  entry.setUint16(28, 1, true); // name length
  entry.setUint8(46, 0x61);
  end64.setUint32(0, 0x06064b50, true);
  end64.setUint32(32, 1, true); // number of entries; they start at offset 0
  locator.setUint32(0, 0x07064b50, true);
  locator.setUint32(8, entry.byteLength, true); // offset of end64
  end.setUint32(0, 0x06054b50, true);
  end.setUint16(8, 0xffff, true);
  end.setUint16(10, 0xffff, true);
  end.setUint32(16, 0xffffffff, true);
  return concat(...[entry, end64, locator, end].map((v) => new Uint8Array(v.buffer)));
}

const realFetch = globalThis.fetch;
const download = vi.fn<typeof fetch>();

function list(archive: Uint8Array, headers: Record<string, string> = {}) {
  download.mockResolvedValue(new Response(archive, { headers }));
  return listCondaFiles("/demo.conda");
}

const listInfo = (infoTarZst: Uint8Array) => list(conda(infoTarZst));
const listTar = (...members: Uint8Array[]) => listInfo(frame(concat(...members, TAR_END)));

beforeEach(() => {
  download.mockReset();
  // zstddec loads its wasm by fetching a data: URL; that one has to be real.
  vi.stubGlobal("fetch", ((input, init) =>
    String(input).startsWith("data:") ? realFetch(input, init) : download(input, init)) as typeof fetch);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("archive", () => {
  it("lists the files of info/paths.json", async () => {
    const archive = conda(frame(concat(PATHS_MEMBER, TAR_END)));
    await expect(list(archive)).resolves.toEqual({
      files: EXPECTED_FILES,
      totalBytes: archive.length,
      pathsVersion: 1,
      runExports: undefined,
    });
  });

  it("takes the total size from Content-Length when there is one", async () => {
    const archive = conda(frame(concat(PATHS_MEMBER, TAR_END)));
    const result = await list(archive, { "content-length": "12345" });
    expect(result.totalBytes).toBe(12345);
  });

  it("rejects a ZIP without an info tar", async () => {
    await expect(list(zipSync({ "metadata.json": strToU8("{}") }))).rejects.toThrow(
      "no info-*.tar.zst member found",
    );
  });

  it("rejects a truncated ZIP", async () => {
    const archive = conda(frame(concat(PATHS_MEMBER, TAR_END)));
    await expect(list(archive.subarray(0, archive.length - 30))).rejects.toThrow("invalid zip data");
  });

  it("rejects a ZIP64 entry without its extra field instead of looping", async () => {
    const archive = zip64WithoutExtraField();
    // In a process of its own first: a synchronous endless loop would block the
    // test runner's time limit as well.
    const script = `
      import { unzipSync } from "fflate";
      try { unzipSync(Uint8Array.from([${archive.join()}])); } catch (e) { console.log(e.message); }`;
    const run = spawnSync("node", ["--input-type=module", "-e", script], {
      encoding: "utf8",
      timeout: 5000,
      killSignal: "SIGKILL",
    });
    expect(run).toMatchObject({ signal: null, stdout: "invalid zip data\n" });

    await expect(list(archive)).rejects.toThrow("invalid zip data");
  }, 10_000);

  it("tells an HTTP error from a blocked request", async () => {
    download.mockResolvedValue(new Response(null, { status: 404 }));
    const http = await listCondaFiles("/demo.conda").catch((e: unknown) => e);
    expect(http).toBeInstanceOf(CondaFilesFetchError);
    expect(http).toMatchObject({ kind: "http", status: 404 });
    expect(isNetworkFetchError(http)).toBe(false);

    download.mockRejectedValue(new TypeError("Failed to fetch"));
    const network = await listCondaFiles("/demo.conda").catch((e: unknown) => e);
    expect(isNetworkFetchError(network)).toBe(true);
  });
});

describe("zstd frames", () => {
  const tar = concat(PATHS_MEMBER, TAR_END);

  it("reads a frame of several blocks", async () => {
    const result = await listInfo(frame(tar, { blockSize: 100 }));
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it("reads a frame that doesn't declare its content size", async () => {
    const result = await listInfo(frame(tar, { sized: false, blockSize: 700 }));
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it("joins consecutive frames, wherever the tar is split", async () => {
    // Inside the first header, inside the payload, inside the padding.
    const [a, b, c] = [70, 530, 1000];
    const result = await listInfo(
      concat(
        frame(tar.subarray(0, a)),
        frame(tar.subarray(a, b), { sized: false }),
        frame(tar.subarray(b, c)),
        frame(tar.subarray(c)),
      ),
    );
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it("steps over a compressed block and a content checksum", async () => {
    const filler = tarMember("info/filler.txt", COMPRESSED_TEXT);
    const payloadEnd = 512 + COMPRESSED_TEXT.length;
    const result = await listInfo(
      concat(
        frame(filler.subarray(0, 512)),
        COMPRESSED_FRAME,
        frame(concat(filler.subarray(payloadEnd), tar)),
      ),
    );
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it("counts one payload byte for an RLE block, whatever its size", async () => {
    // The 1024 zero bytes that end a tar, as a single repeated byte.
    const result = await listInfo(
      concat(
        sizedHeader(1024),
        block(RLE_BLOCK, 1024, new Uint8Array([0]), true),
        frame(tar),
      ),
    );
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it("skips skippable frames before, between and after the others", async () => {
    const result = await listInfo(
      concat(
        skippableFrame(new Uint8Array([1, 2, 3])),
        frame(tar.subarray(0, 512)),
        skippableFrame(new Uint8Array(0), 7),
        frame(tar.subarray(512)),
        // A payload that looks like a frame must not be read as one.
        skippableFrame(new Uint8Array(ZSTD_MAGIC), 15),
      ),
    );
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it.each([
    ["zeros", new Uint8Array(7)],
    ["other bytes", new Uint8Array([0xde, 0xad, 0xbe, 0xef])],
    ["the start of a magic number", new Uint8Array(ZSTD_MAGIC.slice(0, 3))],
  ])("ignores padding after the last frame: %s", async (_label, padding) => {
    const result = await listInfo(concat(frame(tar), padding));
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it("rejects a frame cut in its header", async () => {
    await expect(listInfo(frame(tar).subarray(0, 5))).rejects.toThrow("truncated zstd frame header");
  });

  it("rejects a frame cut in a block header", async () => {
    await expect(listInfo(frame(tar).subarray(0, 11))).rejects.toThrow("truncated zstd block header");
  });

  it.each([
    ["with a content size", true],
    ["without a content size", false],
  ])("rejects a frame cut in its blocks, %s", async (_label, sized) => {
    const whole = frame(tar, { sized, blockSize: 512 });
    const headerLength = sized ? 9 : 6;
    for (const length of [
      headerLength, // before the first block
      headerLength + 3 + 100, // inside a block
      headerLength + 3 + 512, // between two blocks
      whole.length - 1,
    ]) {
      await expect(listInfo(whole.subarray(0, length))).rejects.toThrow("truncated zstd frame");
    }
  });

  it("rejects a cut frame after a complete one", async () => {
    const cut = frame(TAR_END).subarray(0, 300);
    await expect(listInfo(concat(frame(tar), cut))).rejects.toThrow("truncated zstd frame");
  });

  it("rejects a frame cut in its checksum", async () => {
    await expect(listInfo(COMPRESSED_FRAME.subarray(0, -1))).rejects.toThrow("truncated zstd frame");
  });

  it("rejects a reserved block type", async () => {
    const bad = concat(sizedHeader(1), block(RESERVED_BLOCK, 1, new Uint8Array(1), true));
    await expect(listInfo(bad)).rejects.toThrow("reserved zstd block type");
  });

  it("finds nothing in an empty member or in one that isn't zstd", async () => {
    const missing = "info/paths.json not present";
    await expect(listInfo(new Uint8Array(0))).rejects.toThrow(missing);
    await expect(listInfo(tar)).rejects.toThrow(missing);
  });
});

describe("tar members", () => {
  it.each([0, 1, 511, 512, 513])("finds the member behind one of %i bytes", async (size) => {
    const result = await listTar(
      tarMember("info/filler.bin", new Uint8Array(size).fill(0x61)),
      PATHS_MEMBER,
    );
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it("steps over entries that aren't regular files", async () => {
    const result = await listTar(
      tarMember("pax_global_header", "18 comment=abcdef\n", { type: "g" }),
      tarMember("info/", "", { type: "5" }),
      tarMember("info/link", "", { type: "2" }),
      tarMember("info/unknown", "?", { type: "Z" }),
      PATHS_MEMBER,
    );
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it("steps over long names in GNU and PAX form", async () => {
    const longName = "info/" + "n".repeat(150);
    const cut = longName.slice(0, 100); // fills the name field, no NUL
    const result = await listTar(
      tarMember("././@LongLink", longName + "\0", { type: "L" }),
      tarMember(cut, "x"),
      tarMember("info/PaxHeaders/n", `165 path=${longName}\n`, { type: "x" }),
      tarMember(cut, "y"),
      PATHS_MEMBER,
    );
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it("compares the whole name", async () => {
    await expect(
      listTar(
        tarMember("info/paths.json.bak", PATHS_JSON),
        tarMember("paths.json", PATHS_JSON),
      ),
    ).rejects.toThrow("info/paths.json not present");
  });

  it("joins the prefix field to the name", async () => {
    const split = await listTar(tarMember("paths.json", PATHS_JSON, { prefix: "info" }));
    expect(split.files).toEqual(EXPECTED_FILES);

    // "other/info/paths.json" is a different file.
    const other = await listTar(
      tarMember("info/paths.json", '{"paths":[{"_path":"wrong"}]}', { prefix: "other" }),
      PATHS_MEMBER,
    );
    expect(other.files).toEqual(EXPECTED_FILES);
  });

  it("ignores the prefix bytes of an old GNU header", async () => {
    // That format keeps timestamps there.
    const result = await listTar(
      tarMember("info/paths.json", PATHS_JSON, { magic: "ustar  \0", prefix: "14371512345" }),
    );
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it("reads a size field padded with spaces", async () => {
    const size = PATHS_JSON.length.toString(8).padStart(10, " ") + " ";
    const result = await listTar(tarMember("info/paths.json", PATHS_JSON, { sizeField: size }));
    expect(result.files).toEqual(EXPECTED_FILES);
  });

  it("stops at a header whose size isn't a number", async () => {
    await expect(
      listTar(tarMember("info/broken", "", { sizeField: "zzz" }), PATHS_MEMBER),
    ).rejects.toThrow("info/paths.json not present");
  });

  it("rejects an empty paths.json and one cut short by the end of the tar", async () => {
    await expect(listTar(tarMember("info/paths.json", ""))).rejects.toThrow(SyntaxError);
    await expect(listInfo(frame(PATHS_MEMBER.subarray(0, 530)))).rejects.toThrow(SyntaxError);
  });

  it("accepts a paths.json that lists no files", async () => {
    const result = await listTar(tarMember("info/paths.json", "{}"));
    expect(result).toMatchObject({ files: [], pathsVersion: 1 });
  });
});

describe("run exports", () => {
  it("reads info/run_exports.json, keeping only strings", async () => {
    const result = await listTar(
      PATHS_MEMBER,
      tarMember(
        "info/run_exports.json",
        JSON.stringify({ weak: ["a >=1", 2], strong: "b", weak_constrains: ["c <3"] }),
      ),
    );
    expect(result.runExports).toEqual({
      weak: ["a >=1"],
      strong: [],
      weakConstrains: ["c <3"],
      strongConstrains: [],
      noarch: [],
    });
  });

  it.each(["", "{"])("drops a malformed one: %j", async (content) => {
    const result = await listTar(PATHS_MEMBER, tarMember("info/run_exports.json", content));
    expect(result.files).toEqual(EXPECTED_FILES);
    expect(result.runExports).toBeUndefined();
  });
});
