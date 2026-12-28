// s-link-js のシミュレーターを、標準入出力ごしに Python の試験から動かす橋。
//
//   node bridge.mjs <s-link-js のフォルダ>
//
// 標準入力に 1 行 1 件の JSON を受け取り、1 行 1 件の JSON を返す。
//   {"op":"add","config":{...}}          デバイスを作る（SimDeviceConfig）
//   {"op":"send","hex":"F0 ... F7"}      ホストからデバイスへ送る
//   {"op":"advance","ms":10}             シミュレーターの時計を進める
//   {"op":"call","method":"setValue","args":[...]}   SimDevice のメソッドを呼ぶ
//   {"op":"get","name":"subscriptionCount"}          SimDevice のプロパティを読む
//   {"op":"set","name":"silent","value":true}        SimDevice のプロパティを書く
// 返事: {"ok":true,"result":...,"rx":["F0 ... F7", ...]}
//   rx は、前の返事のあとにデバイスがホストへ届けたバイト列（届いた単位ごと）。
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';
import path from 'node:path';

const dir = process.argv[2];
const { createSimulator, createFakeClock } = await import(
  pathToFileURL(path.join(dir, 'src/simulator/index.js')).href
);

const clock = createFakeClock();
const sim = createSimulator({ clock });
let device = null;
let rx = [];

const hex = (bytes) => Array.from(bytes, (b) => b.toString(16).padStart(2, '0').toUpperCase()).join(' ');
const unhex = (text) => Uint8Array.from(text.trim().split(/\s+/).map((b) => parseInt(b, 16)));

async function handle(msg) {
  switch (msg.op) {
    case 'add':
      device = sim.addDevice(msg.config ?? {});
      await device.hostInput.open();
      await device.hostOutput.open();
      device.hostInput.ondata = (bytes) => rx.push(hex(bytes));
      return null;
    case 'send':
      device.hostOutput.send(unhex(msg.hex));
      await clock.advance(0);
      return null;
    case 'advance':
      await clock.advance(msg.ms);
      return null;
    case 'call': {
      const result = device[msg.method](...(msg.args ?? []));
      await clock.advance(0);
      return result ?? null;
    }
    case 'get':
      return device[msg.name] ?? null;
    case 'set':
      device[msg.name] = msg.value;
      return null;
    case 'config':
      device.config[msg.name] = msg.value;
      return null;
    default:
      throw new Error(`unknown op ${msg.op}`);
  }
}

const lines = createInterface({ input: process.stdin });
for await (const line of lines) {
  if (!line.trim()) continue;
  let reply;
  try {
    const result = await handle(JSON.parse(line));
    reply = { ok: true, result };
  } catch (e) {
    reply = { ok: false, error: String(e && e.message ? e.message : e) };
  }
  reply.rx = rx;
  rx = [];
  process.stdout.write(JSON.stringify(reply) + '\n');
}
