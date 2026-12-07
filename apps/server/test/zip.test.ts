import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Readable } from 'node:stream';
import { afterAll, describe, expect, test } from 'vitest';
import { needsZip64, type ZipEntry, zipSize, zipStream } from '../src/files/zip.js';

const dir = mkdtempSync(join(tmpdir(), 'fornax-zip-'));
afterAll(() => rmSync(dir, { recursive: true, force: true }));

/** An entry whose stream comes in two chunks, as a file read does. */
const entry = (name: string, data: Buffer): ZipEntry => ({ name, size: data.length, open: () => Readable.from([data.subarray(0, 3), data.subarray(3)]) });
const collect = async (r: Readable) => {
  const parts: Buffer[] = [];
  for await (const c of r) parts.push(c as Buffer);
  return Buffer.concat(parts);
};

/** A ZIP reader that is not ours: unzip (Linux CI) or the bsdtar of Windows; null when neither is there. */
function externalReader(): { list: (zip: string) => string[]; read: (zip: string, name: string) => Buffer } | null {
  if (spawnSync('unzip', ['-v'], { stdio: 'ignore' }).status === 0) {
    return {
      list: (zip) => {
        execFileSync('unzip', ['-tq', zip]); // throws on a bad CRC or a broken structure
        return execFileSync('unzip', ['-Z1', zip], { encoding: 'utf8' }).split('\n').filter(Boolean);
      },
      read: (zip, name) => execFileSync('unzip', ['-p', zip, name]),
    };
  }
  const root = process.env.SystemRoot;
  const tar = process.platform === 'win32' && root ? join(root, 'System32', 'tar.exe') : null;
  if (tar && existsSync(tar)) {
    return {
      list: (zip) => execFileSync(tar, ['-tf', zip], { encoding: 'utf8' }).split(/\r?\n/).filter(Boolean),
      read: (zip, name) => execFileSync(tar, ['-xOf', zip, name]),
    };
  }
  return null;
}
const reader = externalReader();
if (!reader) console.warn('zip.test: neither unzip nor the Windows tar.exe is here: the ZIP is not checked by another reader');

const files = () => [
  entry('frame_0001.png', Buffer.from('made-up frame one')),
  entry('sub/notes.txt', Buffer.from('Poznámky: ľščť', 'utf8')),
  entry('log.txt', Buffer.alloc(70_000, 'y')),
];
const modified = new Date(Date.UTC(2026, 10, 25, 18, 30, 4));

/** Extra fields of a header: id → data. */
function extras(b: Buffer): Map<number, Buffer> {
  const out = new Map<number, Buffer>();
  for (let at = 0; at < b.length; ) {
    const id = b.readUInt16LE(at);
    const len = b.readUInt16LE(at + 2);
    out.set(id, b.subarray(at + 4, at + 4 + len));
    at += 4 + len;
  }
  return out;
}

type Header = { name: string; version: number; size32: number; csize32: number; offset32: number; extra: Map<number, Buffer> };

/** The central directory entries of a ZIP, each with its local header, walked by hand. */
function headers(zip: Buffer): Array<{ central: Header; local: Header; data: number }> {
  const end = zip.length - 22;
  let count = zip.readUInt16LE(end + 10);
  let at = zip.readUInt32LE(end + 16);
  if (at === 0xffffffff) {
    const z = Number(zip.readBigUInt64LE(end - 20 + 8));
    count = Number(zip.readBigUInt64LE(z + 32));
    at = Number(zip.readBigUInt64LE(z + 48));
  }
  const out = [];
  for (let i = 0; i < count; i++) {
    expect(zip.readUInt32LE(at)).toBe(0x02014b50);
    const nameLen = zip.readUInt16LE(at + 28);
    const extraLen = zip.readUInt16LE(at + 30);
    const central: Header = {
      name: zip.toString('utf8', at + 46, at + 46 + nameLen), version: zip.readUInt16LE(at + 6),
      csize32: zip.readUInt32LE(at + 20), size32: zip.readUInt32LE(at + 24), offset32: zip.readUInt32LE(at + 42),
      extra: extras(zip.subarray(at + 46 + nameLen, at + 46 + nameLen + extraLen)),
    };
    const zip64 = central.extra.get(0x0001);
    const offset = central.offset32 === 0xffffffff ? Number(zip64!.readBigUInt64LE(16)) : central.offset32;
    expect(zip.readUInt32LE(offset)).toBe(0x04034b50);
    const lName = zip.readUInt16LE(offset + 26);
    const lExtra = zip.readUInt16LE(offset + 28);
    const local: Header = {
      name: zip.toString('utf8', offset + 30, offset + 30 + lName), version: zip.readUInt16LE(offset + 4),
      csize32: zip.readUInt32LE(offset + 18), size32: zip.readUInt32LE(offset + 22), offset32: 0,
      extra: extras(zip.subarray(offset + 30 + lName, offset + 30 + lName + lExtra)),
    };
    out.push({ central, local, data: offset + 30 + lName + lExtra });
    at += 46 + nameLen + extraLen + zip.readUInt16LE(at + 32);
  }
  return out;
}

describe('zipStream (spec 14 § 4.2)', () => {
  for (const zip64 of [false, true]) {
    test(`${zip64 ? 'ZIP64' : 'classic'}: the size is known ahead and another reader gets every file back`, async () => {
      const bytes = await collect(zipStream(files(), modified, { zip64 }));
      expect(bytes.length).toBe(zipSize(files(), { zip64 }));
      // The end of central directory record, and before it the ZIP64 record and locator when asked for.
      expect(bytes.readUInt32LE(bytes.length - 22)).toBe(0x06054b50);
      if (zip64) {
        expect(bytes.readUInt32LE(bytes.length - 22 - 20)).toBe(0x07064b50);
        expect(bytes.readUInt32LE(bytes.length - 22 - 20 - 56)).toBe(0x06064b50);
      } else {
        expect(bytes.readUInt16LE(bytes.length - 22 + 10)).toBe(3);
      }
      if (!reader) return;
      const path = join(dir, `t-${zip64}.zip`);
      writeFileSync(path, bytes);
      expect(reader.list(path)).toEqual(['frame_0001.png', 'sub/notes.txt', 'log.txt']);
      expect(reader.read(path, 'sub/notes.txt').toString('utf8')).toBe('Poznámky: ľščť');
      expect(reader.read(path, 'log.txt').equals(Buffer.alloc(70_000, 'y'))).toBe(true);
    });
  }

  test('ZIP64: each local header has the ZIP64 extra field, so readers take the 24-byte data descriptor (APPNOTE 4.3.9.2)', async () => {
    const bytes = await collect(zipStream(files(), modified, { zip64: true }));
    const list = headers(bytes);
    expect(list.map((h) => h.central.name)).toEqual(['frame_0001.png', 'sub/notes.txt', 'log.txt']);
    list.forEach(({ local, data }, i) => {
      expect(local.version).toBe(45);
      expect([local.size32, local.csize32]).toEqual([0xffffffff, 0xffffffff]);
      const x = local.extra.get(0x0001);
      expect(x?.length).toBe(16); // both sizes, 0 here: the data descriptor carries them (bit 3)
      expect([x!.readBigUInt64LE(0), x!.readBigUInt64LE(8)]).toEqual([0n, 0n]);
      // Data, then a 24-byte descriptor with 8-byte sizes, then the next header.
      const size = files()[i]!.size;
      const d = data + size;
      expect(bytes.readUInt32LE(d)).toBe(0x08074b50);
      expect([bytes.readBigUInt64LE(d + 8), bytes.readBigUInt64LE(d + 16)]).toEqual([BigInt(size), BigInt(size)]);
      expect(bytes.readUInt32LE(d + 24)).toBe(i < 2 ? 0x04034b50 : 0x02014b50);
    });
  });

  for (const zip64 of [false, true]) {
    test(`${zip64 ? 'ZIP64' : 'classic'}: the extended timestamp (0x5455) gives the UTC time; the DOS time stays UTC`, async () => {
      const list = headers(await collect(zipStream(files(), modified, { zip64 })));
      const unix = Buffer.alloc(5);
      unix.writeUInt8(1, 0); // only the modification time
      unix.writeUInt32LE(modified.getTime() / 1000, 1);
      for (const { central, local } of list) {
        expect(local.extra.get(0x5455)?.toString('hex')).toBe(unix.toString('hex'));
        expect(central.extra.get(0x5455)?.toString('hex')).toBe(unix.toString('hex'));
        expect(central.extra.has(0x0001)).toBe(zip64);
      }
      const bytes = await collect(zipStream(files(), modified, { zip64 }));
      const cd = bytes.indexOf(Buffer.from([0x50, 0x4b, 0x01, 0x02]));
      // 18:30:04 on 2026-11-25, as before.
      expect(bytes.readUInt16LE(cd + 12)).toBe((18 << 11) | (30 << 5) | 2);
      expect(bytes.readUInt16LE(cd + 14)).toBe((46 << 9) | (11 << 5) | 25);
    });
  }

  test('an entry that ends early fails the stream', async () => {
    const short: ZipEntry = { name: 'a.bin', size: 10, open: () => Readable.from([Buffer.from('abc')]) };
    await expect(collect(zipStream([short], modified))).rejects.toThrow('a.bin has 3 bytes, not 10');
  });

  test('an entry longer than its size fails the stream before any extra byte goes out', async () => {
    const long: ZipEntry = { name: 'a.bin', size: 3, open: () => Readable.from([Buffer.from('ab'), Buffer.from('cdEXTRA')]) };
    const sent: Buffer[] = [];
    const run = async () => {
      for await (const c of zipStream([long], modified)) sent.push(c as Buffer);
    };
    await expect(run()).rejects.toThrow('a.bin has more than 3 bytes');
    expect(Buffer.concat(sent).includes('EXTRA')).toBe(false);
    expect(Buffer.concat(sent).includes('cd')).toBe(false);
  });
});

describe('needsZip64', () => {
  const sized = (size: number): ZipEntry => ({ name: 'x', size, open: () => Readable.from([]) });
  test('only for a file or an offset of 4 GiB or more, or 65 535 entries', () => {
    expect(needsZip64(files())).toBe(false);
    expect(needsZip64([sized(0xffffffff)])).toBe(true);
    expect(needsZip64([sized(0x80000000), sized(0x80000000)])).toBe(true);
    expect(needsZip64(Array.from({ length: 65_535 }, () => sized(0)))).toBe(true);
  });
});
