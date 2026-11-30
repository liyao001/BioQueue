"""Making templates easy to write: starters, conversion, checks, and messages."""

import json

from django.urls import reverse

from QueueDB.models import ProtocolList, Step
from QueueDB.protocol_template import (
    ProtocolTemplateError,
    expand_document,
    normalize_template,
)
from ui import services
from ui.template_editor import edit_template_document, read_template_form, template_preview
from ui.template_examples import EXAMPLES
from ui.tests import Ui3TestCase


def each_sample(*steps, after=()):
    return {"samples": {"group": 1}, "blocks": {}, "pipeline": [{"map": "samples", "steps": list(steps)}, *after]}


class StarterTests(Ui3TestCase):
    def test_every_starter_saves_as_it_is(self):
        for item in EXAMPLES:
            document, _description = services.template_starter(item["key"])
            with self.subTest(item["key"]):
                normalize_template(document)

    def test_create_page_fills_the_chosen_starter(self):
        self.login()
        page = self.client.get(reverse("ui3:protocol_template_create") + "?example=merge")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "{{samples.bam}}")
        self.assertContains(page, 'aria-current="true"')
        self.assertContains(page, "Align each sample, merge every sample&#x27;s BAM")
        self.assertContains(page, "Add block call")
        unknown = self.client.get(reverse("ui3:protocol_template_create") + "?example=nope")
        self.assertContains(unknown, "Processing {{sample.name}} with {{sample.r1}}")

    def test_blank_starter_has_its_command_in_for_each_sample(self):
        document = services.blank_template_document()
        self.assertEqual(document["blocks"], {})
        self.assertEqual(document["pipeline"][0]["map"], "samples")
        self.assertEqual(document["pipeline"][0]["steps"][0]["software"], "echo")


class SaveCheckTests(Ui3TestCase):
    def test_merge_above_the_samples_cannot_be_saved(self):
        document = {
            "pipeline": [
                {"software": "samtools", "parameter": "merge out.bam {{samples.bam}}"},
                {"map": "samples", "steps": [{"software": "bwa", "outputs": {"bam": "{{sample.prefix}}.bam"}}]},
            ],
        }
        with self.assertRaises(ProtocolTemplateError) as caught:
            normalize_template(document)
        self.assertEqual(
            str(caught.exception),
            "Pipeline › command 1 (samtools): Unknown sample field 'bam'.",
        )
        self.assertEqual(caught.exception.path, ["pipeline", 0])

    def test_numbered_sample_is_checked_with_enough_samples(self):
        document = each_sample(
            {"software": "echo", "outputs": {"bam": "{{sample.prefix}}.bam"}},
            after=[{"software": "echo", "parameter": "{{samples.3.bam}}"}],
        )
        normalize_template(document)

    def test_metadata_fields_save_and_preview_as_placeholders(self):
        document = each_sample({"software": "echo", "parameter": "--cond {{sample.condition}} {{sample.r1}}"})
        normalize_template(document)
        preview = template_preview(document)
        self.assertEqual(preview["error"], "")
        self.assertEqual(preview["metadata"], ["condition"])
        self.assertEqual(preview["steps"][0].parameter, "--cond <condition> sample1.fq.gz")

    def test_preview_uses_example_files_and_job_name(self):
        document = {
            "samples": {"group": 2},
            "pipeline": [{"map": "samples", "steps": [
                {"software": "fastp", "parameter": "-i {{sample.r1}} -I {{sample.r2}} -o {{sample.prefix}}.fq.gz"},
            ]}],
        }
        preview = template_preview(document)
        self.assertEqual(preview["files"][:2], ["sample1_R1.fq.gz", "sample1_R2.fq.gz"])
        self.assertEqual(
            preview["steps"][1].parameter,
            "-i sample2_R1.fq.gz -I sample2_R2.fq.gz -o JOB_rep2.fq.gz",
        )


class LocatedErrorTests(Ui3TestCase):
    def test_messages_name_the_entry(self):
        cases = [
            (each_sample({"software": "a"}, {"software": ""}),
             "Pipeline › for each sample (entry 1) › command 2 (no software): Enter the software this command runs."),
            ({"pipeline": [{"software": "multiqc", "parameter": "{{sample.name}}"}]},
             "Pipeline › command 1 (multiqc): {{sample}} is only valid inside a sample map."),
            (each_sample({"call": ""}, {"software": "x"}),
             "Pipeline › for each sample (entry 1) › block call 1 (no block chosen): Choose a block for this call."),
        ]
        for document, message in cases:
            with self.subTest(message):
                with self.assertRaisesMessage(ProtocolTemplateError, message):
                    normalize_template(document)

    def test_block_error_says_where_the_block_is_called(self):
        document = {
            "blocks": {"report": {"steps": [{"software": "echo", "parameter": "{{sample.name}}"}]}},
            "pipeline": [{"software": "true"}, {"call": "report"}],
        }
        with self.assertRaises(ProtocolTemplateError) as caught:
            normalize_template(document)
        self.assertEqual(
            str(caught.exception),
            "Block 'report' › command 1 (echo): {{sample}} is only valid inside a sample map. "
            "This block is called from Pipeline › block call 2 (report).",
        )
        self.assertEqual(caught.exception.path, ["blocks", "report", "steps", 0])

    def test_swapped_letters_are_a_typo(self):
        document = each_sample(
            {"software": "bwa", "outputs": {"bam": "{{sample.prefix}}.bam"}},
            after=[{"software": "samtools", "parameter": "merge {{samples.bma}}"}],
        )
        with self.assertRaisesMessage(ProtocolTemplateError, "Pipeline › command 2 (samtools): Unknown sample field 'bma'. Did you mean 'bam'?"):
            normalize_template(document)

    def test_editor_marks_the_failing_entry(self):
        document = each_sample({"software": "a"}, {"software": ""})
        context = services.template_editor_context(document, [], "visual")
        nodes = context["editor"]["pipeline"]["nodes"][0]["children"]["nodes"]
        self.assertEqual(nodes[0]["error"], "")
        self.assertIn("Enter the software", nodes[1]["error"])

    def test_form_errors_are_readable(self):
        with self.assertRaisesMessage(ProtocolTemplateError, "Files per sample must be a whole number."):
            read_template_form({
                "template": json.dumps(each_sample({"software": "a"})),
                "template_mode": "visual",
                'ti:["samples","group"]': "",
            })
        with self.assertRaisesMessage(ProtocolTemplateError, "Reload the page"):
            read_template_form({
                "template": json.dumps(each_sample({"software": "a"})),
                "template_mode": "visual",
                'tf:["pipeline",4,"software"]': "x",
            })


class BlockArgumentTests(Ui3TestCase):
    def blocks(self):
        return {"align": {"steps": [{"software": "bwa", "parameter": "mem {{ref}} {{reads}} -t {{threads||4}}"}]}}

    def test_argument_the_block_never_reads(self):
        document = {"blocks": self.blocks(), "pipeline": [{"map": "samples", "steps": [
            {"call": "align", "args": {"ref": "/r.fa", "read": "{{sample.r1}}"}},
        ]}]}
        with self.assertRaisesMessage(
            ProtocolTemplateError,
            "Pipeline › for each sample (entry 1) › block call 1 (align): "
            "Block 'align' does not use the argument 'read'. Did you mean 'reads'?",
        ):
            normalize_template(document)

    def test_call_that_leaves_out_an_argument_another_call_passes(self):
        document = {"blocks": self.blocks(), "pipeline": [
            {"map": "samples", "steps": [{"call": "align", "args": {"ref": "/r.fa", "reads": "{{sample.r1}}"}}]},
            {"call": "align", "args": {"reads": "merged.fq"}},
        ]}
        with self.assertRaisesMessage(ProtocolTemplateError, "Pipeline › block call 2 (align): This call does not pass 'ref'."):
            normalize_template(document)

    def test_arguments_with_defaults_and_job_parameters_are_fine(self):
        document = {"blocks": self.blocks(), "pipeline": [{"map": "samples", "steps": [
            {"call": "align", "args": {"ref": "/r.fa", "reads": "{{sample.r1}}"}},
        ]}]}
        normalize_template(document)
        once = {"blocks": self.blocks(), "pipeline": [{"call": "align"}]}
        normalize_template(once)


class SampleNameTests(Ui3TestCase):
    def document(self):
        return each_sample({"software": "echo", "parameter": "-o {{sample.prefix}}.bam"})

    def test_duplicate_names_are_refused(self):
        sheet = json.dumps([{"name": "s1"}, {"name": "s1"}])
        with self.assertRaisesMessage(ProtocolTemplateError, "Samples 1 and 2 are both named 's1'."):
            expand_document(self.document(), "a;b", sheet)

    def test_unsafe_names_are_refused(self):
        sheet = json.dumps([{"name": "my sample/1"}])
        with self.assertRaisesMessage(ProtocolTemplateError, "Sample 1 name 'my sample/1' can only use letters"):
            expand_document(self.document(), "a", sheet)

    def test_job_parameter_in_a_name_pattern_is_allowed(self):
        document = self.document()
        document["samples"]["name"] = "{{CONDITION}}_rep{{index}}"
        steps = expand_document(document, "a;b", "")
        self.assertEqual(steps[1].parameter, "-o {{JobName}}_{{CONDITION}}_rep2.bam")


class EditorActionTests(Ui3TestCase):
    def test_block_call_needs_a_block(self):
        document = each_sample({"software": "a"})
        with self.assertRaisesMessage(ProtocolTemplateError, "Add a reusable block first"):
            edit_template_document(document, "add_call", json.dumps(["pipeline", 0, "steps"]))

    def test_save_error_on_the_protocol_page_marks_the_entry(self):
        self.protocol.template = normalize_template(each_sample({"software": "a"}))
        self.protocol.save()
        self.login()
        broken = each_sample({"software": "a"}, {"software": ""})
        response = self.client.post(
            reverse("ui3:protocol_update", args=[self.protocol.id]),
            {"name": "RNA-seq", "template": json.dumps(broken), "template_mode": "json"},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "command 2 (no software)", status_code=400)
        self.assertContains(response, 'id="template-editor" hx-swap-oob="outerHTML"', status_code=400)
        self.protocol.refresh_from_db()
        self.assertEqual(json.loads(self.protocol.template)["pipeline"][0]["steps"][0]["software"], "a")


class ConvertTests(Ui3TestCase):
    def setUp(self):
        super().setUp()
        for order, (software, parameter) in enumerate([
            ("fastp", "-i {{InputFile:1}} -I {{InputFile:2}} -o {{JobName}}.fq.gz"),
            ("bwa", "mem {{BWA_INDEX}} {{LastOutput}} > {{JobName}}.sam"),
        ], start=1):
            Step.objects.create(
                parent=self.protocol, software=software, parameter=parameter,
                step_order=order, hash=services.compute_step_hash(software, parameter), user=self.user,
            )

    def test_per_sample_conversion_rewrites_inputs_and_names(self):
        document, notes = services.template_document_from_steps(self.protocol, per_sample=True)
        self.assertEqual(document["samples"]["group"], 2)
        steps = document["pipeline"][0]["steps"]
        self.assertEqual(steps[0]["parameter"], "-i {{sample.r1}} -I {{sample.r2}} -o {{sample.prefix}}.fq.gz")
        self.assertEqual(steps[1]["parameter"], "mem {{BWA_INDEX}} {{LastOutput}} > {{sample.prefix}}.sam")
        self.assertTrue(any("Files per sample is 2" in note for note in notes))
        self.assertTrue(any("Check command 2" in note for note in notes))

    def test_view_creates_a_template_and_keeps_the_original(self):
        self.login()
        response = self.client.post(
            reverse("ui3:protocol_convert_template", args=[self.protocol.id]),
            {"name": "RNA-seq per sample", "mode": "per_sample"},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Created template")
        dest = ProtocolList.objects.get(name="RNA-seq per sample", user=self.user)
        self.assertTrue(dest.template)
        self.assertTrue(dest.ver)
        self.assertEqual(Step.objects.filter(parent=self.protocol).count(), 2)
        self.assertFalse((ProtocolList.objects.get(pk=self.protocol.id).template or "").strip())

    def test_run_once_keeps_commands_unchanged(self):
        self.login()
        response = self.client.post(
            reverse("ui3:protocol_convert_template", args=[self.protocol.id]),
            {"name": "once", "mode": "once"},
        )
        self.assertEqual(response.status_code, 302)
        dest = ProtocolList.objects.get(name="once", user=self.user)
        pipeline = json.loads(dest.template)["pipeline"]
        self.assertEqual(pipeline[0]["parameter"], "-i {{InputFile:1}} -I {{InputFile:2}} -o {{JobName}}.fq.gz")

    def test_refused_for_templates_and_other_users_private_protocols(self):
        self.login()
        foreign = self.client.post(
            reverse("ui3:protocol_convert_template", args=[self.other_protocol.id]),
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(foreign.status_code, 403)
        self.protocol.template = normalize_template(each_sample({"software": "a"}))
        self.protocol.save()
        again = self.client.post(
            reverse("ui3:protocol_convert_template", args=[self.protocol.id]),
            HTTP_HX_REQUEST="true",
        )
        self.assertContains(again, "already a template", status_code=400)

    def test_detail_page_offers_make_template_only_for_step_protocols(self):
        self.login()
        page = self.client.get(reverse("ui3:protocols") + "?select={}".format(self.protocol.id))
        self.assertContains(page, "Make template")
        self.assertContains(page, reverse("ui3:protocol_convert_template", args=[self.protocol.id]))
