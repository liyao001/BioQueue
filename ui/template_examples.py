"""Starter templates offered on the New Template page.

Each one is a complete template that saves as is. The commands are common
tools so the shape is recognisable; replace them with your own. A starter
only fills the editor. Nothing is stored until Create protocol.
"""

import copy

from .template_editor import blank_template_document

EXAMPLES = (
    {
        "key": "blank",
        "title": "One command per sample",
        "summary": "The smallest template: a single command that runs for every input file.",
        "description": "",
        "document": None,
    },
    {
        "key": "qc",
        "title": "Quality check, then one report",
        "summary": "FastQC on each file, then MultiQC once over every sample.",
        "description": "FastQC for each sample, then a MultiQC report for the job.",
        "document": {
            "samples": {"group": 1, "name": "rep{{index}}", "fields": {}},
            "blocks": {},
            "pipeline": [
                {
                    "map": "samples",
                    "steps": [
                        {
                            "software": "fastqc",
                            "parameter": "-t {{ThreadN}} -o . {{sample.r1}}",
                        },
                    ],
                },
                {"software": "multiqc", "parameter": "-n {{JobName}}_multiqc.html ."},
            ],
        },
    },
    {
        "key": "paired",
        "title": "Paired-end trim and align",
        "summary": "Two files per sample. Trim with fastp, align with bwa, sort with samtools.",
        "description": "Trim and align paired-end reads for each sample.",
        "document": {
            "samples": {"group": 2, "name": "rep{{index}}", "fields": {}},
            "blocks": {},
            "pipeline": [
                {
                    "map": "samples",
                    "steps": [
                        {
                            "software": "fastp",
                            "parameter": (
                                "-i {{sample.r1}} -I {{sample.r2}} "
                                "-o {{sample.prefix}}_R1.trim.fq.gz -O {{sample.prefix}}_R2.trim.fq.gz "
                                "-j {{sample.prefix}}.fastp.json"
                            ),
                            "outputs": {
                                "trim_r1": "{{sample.prefix}}_R1.trim.fq.gz",
                                "trim_r2": "{{sample.prefix}}_R2.trim.fq.gz",
                            },
                        },
                        {
                            "software": "bwa",
                            "parameter": (
                                "mem -t {{ThreadN}} {{BWA_INDEX}} {{sample.trim_r1}} {{sample.trim_r2}} "
                                "| samtools sort -o {{sample.prefix}}.bam -"
                            ),
                            "outputs": {"bam": "{{sample.prefix}}.bam"},
                        },
                        {"software": "samtools", "parameter": "index {{sample.bam}}"},
                    ],
                },
            ],
        },
    },
    {
        "key": "merge",
        "title": "Per sample, then merge",
        "summary": (
            "Align each sample, merge the BAMs, and make coverage tracks with a reusable "
            "block called for each sample and again for the merged file."
        ),
        "description": "Align each sample, merge every sample's BAM, and make coverage tracks.",
        "document": {
            "samples": {"group": 1, "name": "rep{{index}}", "fields": {}},
            "blocks": {
                "coverage": {
                    "steps": [
                        {
                            "software": "bamCoverage",
                            "parameter": "-b {{bam}} -o {{label}}.bw --normalizeUsing CPM",
                        },
                    ],
                },
            },
            "pipeline": [
                {
                    "map": "samples",
                    "steps": [
                        {
                            "software": "bowtie2",
                            "parameter": (
                                "-p {{ThreadN}} -x {{BOWTIE2_INDEX}} -U {{sample.r1}} "
                                "| samtools sort -o {{sample.prefix}}.bam -"
                            ),
                            "outputs": {"bam": "{{sample.prefix}}.bam"},
                        },
                        {"software": "samtools", "parameter": "index {{sample.bam}}"},
                        {"call": "coverage", "args": {"bam": "{{sample.bam}}", "label": "{{sample.prefix}}"}},
                    ],
                },
                {
                    "software": "samtools",
                    "parameter": "merge -f {{JobName}}_merged.bam {{samples.bam}}",
                    "outputs": {"merged_bam": "{{JobName}}_merged.bam"},
                },
                {"software": "samtools", "parameter": "index {{shared.merged_bam}}"},
                {"call": "coverage", "args": {"bam": "{{shared.merged_bam}}", "label": "{{JobName}}_merged"}},
            ],
        },
    },
)


def list_examples():
    return [{key: item[key] for key in ("key", "title", "summary")} for item in EXAMPLES]


def example_document(key):
    """``(document, description)`` for a starter, or the blank starter."""
    for item in EXAMPLES:
        if item["key"] == key and item["document"] is not None:
            return copy.deepcopy(item["document"]), item["description"]
    return blank_template_document(), ""
