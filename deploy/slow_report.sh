#!/bin/bash
# Read-only: why the app feels slow (24/12/2026). Changes nothing.
#   bash ~/infinia-labour-tool/deploy/slow_report.sh
echo "=== SERVER ==="; uptime; free -m | head -2
echo "=== APP (memory, workers) ==="; systemctl show infinia -p MemoryCurrent -p MemoryMax -p NRestarts -p ActiveEnterTimestamp | sed 's/MemoryCurrent=/MemoryCurrent(MB)=/'
ps -eo pid,pcpu,pmem,rss,etime,args --sort=-pcpu | grep -E "uvicorn|gunicorn|python|postgres" | grep -v grep | head -8 | awk '{printf "%s cpu%s%% mem%s%% %dMB up %s %s %s %s\n",$1,$2,$3,$4/1024,$5,$6,$7,$8}'
echo "=== SLOW REQUESTS, last 24 hours (over 4 s), most frequent ==="
sudo journalctl -u infinia --since "24 hours ago" --no-pager -o cat | grep "^SLOW" | sed -E 's#/[0-9]+(/|$| )#/N\1#g' | awk '{n[$3" "$4]++; t[$3" "$4]+=$2+0; if ($2+0>m[$3" "$4]) m[$3" "$4]=$2+0} END {for (k in n) printf "%4d x  avg %5.1fs  max %5.1fs  %s\n", n[k], t[k]/n[k], m[k], k}' | sort -rn | head -15
echo "=== SLOW REQUESTS, last hour ==="; sudo journalctl -u infinia --since "1 hour ago" --no-pager -o cat | grep -c "^SLOW"
echo "=== ERRORS, last hour ==="; sudo journalctl -u infinia --since "1 hour ago" --no-pager -o cat | grep -E "Traceback|Error|Killed|MemoryError" | sort | uniq -c | sort -rn | head -6
echo "=== DATABASE ==="; sudo -u postgres psql -tAc "select state, count(*) from pg_stat_activity where datname is not null group by 1" 2>/dev/null
sudo -u postgres psql -tAc "select round(extract(epoch from now()-query_start)) || 's  ' || left(regexp_replace(query, '\s+', ' ', 'g'), 90) from pg_stat_activity where state='active' and query not like '%pg_stat_activity%' order by query_start limit 5" 2>/dev/null
echo "=== DISK ==="; df -h / | tail -1
