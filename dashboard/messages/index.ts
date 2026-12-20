/**
 * All messages: the shared files, and one pair per feature under its id, e.g.
 * `useTranslations("p1")`. Typed against English, so a missing Hindi message
 * fails the type check.
 */

import p1En from "./features/p1.en.json";
import p2En from "./features/p2.en.json";
import p3En from "./features/p3.en.json";
import p4En from "./features/p4.en.json";
import b1En from "./features/b1.en.json";
import b2En from "./features/b2.en.json";
import b3En from "./features/b3.en.json";
import b4En from "./features/b4.en.json";
import b5En from "./features/b5.en.json";
import b6En from "./features/b6.en.json";
import b7En from "./features/b7.en.json";
import b8En from "./features/b8.en.json";
import p1Hi from "./features/p1.hi.json";
import p2Hi from "./features/p2.hi.json";
import p3Hi from "./features/p3.hi.json";
import p4Hi from "./features/p4.hi.json";
import b1Hi from "./features/b1.hi.json";
import b2Hi from "./features/b2.hi.json";
import b3Hi from "./features/b3.hi.json";
import b4Hi from "./features/b4.hi.json";
import b5Hi from "./features/b5.hi.json";
import b6Hi from "./features/b6.hi.json";
import b7Hi from "./features/b7.hi.json";
import b8Hi from "./features/b8.hi.json";
import enShared from "./en.json";
import hiShared from "./hi.json";

const en = { ...enShared, p1: p1En, p2: p2En, p3: p3En, p4: p4En, b1: b1En, b2: b2En, b3: b3En, b4: b4En, b5: b5En, b6: b6En, b7: b7En, b8: b8En };

export type Messages = typeof en;

const hi: Messages = {
  ...hiShared, p1: p1Hi, p2: p2Hi, p3: p3Hi, p4: p4Hi, b1: b1Hi, b2: b2Hi, b3: b3Hi, b4: b4Hi, b5: b5Hi, b6: b6Hi, b7: b7Hi, b8: b8Hi,
};

export const MESSAGES = { en, hi };
