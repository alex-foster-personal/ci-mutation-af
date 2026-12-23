#!/usr/bin/env bash
# Usage: book.sh SEATS_WANTED SEATS_FREE
wanted=$1
free=$2
if [ "$wanted" -lt 1 ]; then echo "ask for at least one seat"; exit 2; fi
if [ "$wanted" -gt "$free" ]; then echo "not enough seats"; exit 1; fi
echo "booked $wanted"
