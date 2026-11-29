#!/usr/bin/env bash
# Hardware gate for the boardctl ec plugin on the MS-02 Ultra. Run as root with the operator present.
# Runs against the INSTALLED ms_ec module: never insmod or rmmod. Based on scratchpad/power/drvtest2.sh.
P=/sys/module/ms_ec/parameters; XB=$P/xram_base; H=/sys/class/hwmon
EXPECT=227E39989FCD19EC22FC5F3
LOGDIR=/root/ms-ec-fanctl; LOG=$LOGDIR/gate-$(date +%F).log
[ "$(id -u)" = 0 ] || { echo "ABORT: run as root"; exit 1; }
[ "$(cat /sys/module/ms_ec/srcversion 2>/dev/null)" = "$EXPECT" ] || { echo "ABORT: running srcversion is not $EXPECT"; exit 1; }
[ "$(modinfo -F srcversion ms_ec)" = "$EXPECT" ] || { echo "ABORT: installed srcversion is not $EXPECT"; exit 1; }
systemctl is-active --quiet boardctl && { echo "ABORT: boardctl is running; it also writes xram_base"; exit 1; }
for g in $(nvidia-smi --query-gpu=temperature.gpu --format=csv,noheader,nounits 2>/dev/null); do
  [ "$g" -lt 80 ] || { echo "ABORT: a GPU core reads ${g} C, at or above the 80 C stop"; exit 1; }
done
mkdir -p "$LOGDIR" && exec > >(tee -a "$LOG") 2>&1
WD0=$(cat $P/watchdog_s)
xr() { echo $1 > $XB; /usr/bin/grep -E "^$2:" /sys/kernel/debug/ms_ec/xram | awk -v c=$3 '{print $c}'; echo 0x1900 > $XB; }
hw() { for d in $H/hwmon*; do [ "$(cat $d/name)" = ms_ec ] && echo $d; done; }
duty() { echo "$(xr 0x1800 1800 5) $(xr 0x1800 1800 6) $(xr 0x1800 1800 7) $(xr 0x1800 1800 8)"; }
pts() { echo 0x0600 > $XB; /usr/bin/grep -E '^0690:' /sys/kernel/debug/ms_ec/xram | awk '{print $7,$8,$9,$10}'; echo 0x1900 > $XB; }
pass=0; fail=0
ok() { if [ "$2" = "$3" ]; then echo "PASS $1: $2"; pass=$((pass+1)); else echo "FAIL $1: got [$2] want [$3]"; fail=$((fail+1)); fi; }
cleanup() {
  for e in $(hw)/pwm*_enable; do echo 2 > $e 2>/dev/null; done
  echo 0 > $P/allow_write; echo "$WD0" > $P/watchdog_s
  echo "cleanup: enables $(cat $(hw)/pwm1_enable $(hw)/pwm2_enable $(hw)/pwm3_enable $(hw)/pwm4_enable | tr '\n' ' ') allow_write $(cat $P/allow_write) watchdog $(cat $P/watchdog_s) duty $(duty) pts $(pts)"
}
trap cleanup EXIT
echo "== before $(date +%T): duty $(duty) pts $(pts)"
[ "$(duty | cut -d' ' -f2-)" = "c8 c8 c8" ] && [ "$(pts)" = "64 a0 c8 c8" ] || { echo "ABORT: baseline SYS/PCIE duty not c8 c8 c8 or curve not 64 a0 c8 c8"; trap - EXIT; exit 1; }
h=$(hw)
# The raw steps below bypass every floor; at idle they clear the factory duty, above about 78 C they would not.
for t in $(cat $h/temp1_input $h/temp2_input $h/temp3_input); do
  [ $((t / 1000)) -lt 60 ] || { echo "ABORT: an EC temperature reads $((t / 1000)) C, at or above 60 C"; trap - EXIT; exit 1; }
done
echo "== A: allow_write=0"
echo 0 > $P/allow_write; ok A.param "$(cat $P/allow_write)" "N"
echo 1 > $h/pwm2_enable 2>/dev/null; ok A.write-refused "$?" 1
ok A.enables "$(cat $h/pwm1_enable $h/pwm2_enable $h/pwm3_enable $h/pwm4_enable | tr '\n' ' ')" "2 2 2 2 "
echo "A pwm reads $(cat $h/pwm1 $h/pwm2 $h/pwm3 $h/pwm4 | tr '\n' ' ') fans $(cat $h/fan1_input $h/fan2_input $h/fan3_input | tr '\n' ' ')"
ok A.duty-untouched "$(duty | cut -d' ' -f2-) $(pts)" "c8 c8 c8 64 a0 c8 c8"
echo "== B: allow_write switched on at runtime"
echo 1 > $P/allow_write; ok B.param "$(cat $P/allow_write)" "Y"
ok B.mode "$(stat -c %a $h/pwm2 | tr '\n' ' ')" "644 "
echo 180 > $h/pwm2 2>/dev/null; ok B.pwm-in-firmware-refused "$?" 1
echo 3 > $h/pwm2_enable 2>/dev/null; ok B.enable3-refused "$?" 1
for ch in 2 3 4; do
  col=$((4 + ch))
  echo 1 > $h/pwm${ch}_enable; ok B$ch.manual "$(cat $h/pwm${ch}_enable) $(xr 0x1800 1800 $col)" "1 c8"
  echo 180 > $h/pwm$ch; sleep 1; ok B$ch.pwm180 "$(xr 0x1800 1800 $col) $(cat $h/pwm$ch)" "8d 180"
  echo 100 > $h/pwm$ch; sleep 1; ok B$ch.pwm100 "$(xr 0x1800 1800 $col)" "4e"
  echo "B$ch fans $(cat $h/fan1_input $h/fan2_input $h/fan3_input | tr '\n' ' ')"
  echo 2 > $h/pwm${ch}_enable; sleep 1; ok B$ch.firmware "$(cat $h/pwm${ch}_enable) $(xr 0x1800 1800 $col)" "2 c8"
done
echo 1 > $h/pwm1_enable; ok B1.manual "$(cat $h/pwm1_enable) $(pts)" "1 c8 c8 c8 c8"
echo 128 > $h/pwm1; ok B1.pwm128 "$(pts)" "64 64 64 64"
echo 2 > $h/pwm1_enable; ok B1.firmware "$(cat $h/pwm1_enable) $(pts)" "2 64 a0 c8 c8"
echo "== C: watchdog 5 s"
echo 5 > $P/watchdog_s
echo 1 > $h/pwm2_enable; echo 180 > $h/pwm2; sleep 1; ok C.manual "$(xr 0x1800 1800 6)" "8d"
sleep 9; ok C.handback "$(cat $h/pwm2_enable) $(xr 0x1800 1800 6)" "2 c8"
dmesg | /usr/bin/grep -E 'no write for' | tail -1
echo "$WD0" > $P/watchdog_s
echo "== E: allow_write off at runtime while manual"
echo 1 > $h/pwm2_enable; echo 180 > $h/pwm2; sleep 1; ok E.manual "$(xr 0x1800 1800 6)" "8d"
echo 0 > $P/allow_write; sleep 1; ok E.released "$(cat $P/allow_write) $(cat $h/pwm2_enable) $(xr 0x1800 1800 6)" "N 2 c8"
echo 1 > $h/pwm2_enable 2>/dev/null; ok E.write-refused "$?" 1
trap - EXIT
cleanup
echo "== result: $pass pass, $fail fail; running $(cat /sys/module/ms_ec/srcversion) installed $(modinfo -F srcversion ms_ec)"
[ "$fail" = 0 ]
