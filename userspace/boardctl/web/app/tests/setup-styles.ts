import { StyleSheet } from "@emotion/sheet";

// MUI's input padding rules of this shape take jsdom 0.7 ms a match, and getComputedStyle matches every rule. jsdom
// has no layout, so no test can see the padding they set. Every other rule is still inserted.
const SLOW = ".MuiInputBase-root:has(";
const insert = StyleSheet.prototype.insert;
StyleSheet.prototype.insert = function (this: StyleSheet, rule: string) {
  if (!rule.startsWith(SLOW)) insert.call(this, rule);
};
