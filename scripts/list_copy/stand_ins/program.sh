#!/bin/sh
# One stand-in for each program that would leave the box. The name of the link selects the answer.
exec "$SEALED_PYTHON" -I /sealed/stand_ins/programs.py "${0##*/}" "$@"
