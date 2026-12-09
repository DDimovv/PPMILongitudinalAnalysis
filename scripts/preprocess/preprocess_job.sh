#!/bin/bash
#SBATCH --job-name ppmi_mn_prep
#SBATCH --output logs/preprocess_%j.out
#SBATCH --partition=openlab-queue
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=32
#SBATCH --mem=64G
#SBATCH --time=06:00:00
set -euo pipefail

WORKERS=${WORKERS:-8}
THREADS=${THREADS:-4}
python3 scripts/preprocess/preprocess_medicalnet.py --workers "$WORKERS" --threads "$THREADS" ${ARGS:-}
