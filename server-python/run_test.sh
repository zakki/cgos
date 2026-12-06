#!/bin/bash

PYTHONPATH=./cgos${PYTHONPATH:+:$PYTHONPATH} python3 -m unittest discover -s tests -t .
