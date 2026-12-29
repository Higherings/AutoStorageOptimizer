# igarcia 2026-12
# Version 2.0.0
# Automation for Compute Optimizer Recommendations for EBS (Storage)
# It will change the EBS Volume to the configuration recommended by AWS Compute Optimizer and send an email about it
# You can set a TAG and Value for the EBS volumes that this Lambda will SKIP, by default it covers all EBS volumes
# To simulate without changing any volume, invoke it with the event: {"dry_run": true}

import os
import json
import traceback
import boto3
from botocore.exceptions import ClientError

RISK = os.environ['RISK'] # Maximum accepted risk: 0 No Risk, 1 Very Low, 2 Low, 3 Medium, 4 High. Recommended 1
TAGBUSQUEDA = os.environ['TAGBUSQUEDA']
TAGVALOR = os.environ['TAGVALOR']
TOPIC = os.environ['TOPIC']
CORREO = os.environ['CORREO']
# Volume types that will never be used as target: io1, io2, io2a, gp2, gp3, gp3a, st1, sc1, standard
EXCEPTIONS = [e.strip().lower() for e in os.getenv('EXCEPTIONS', default='-').split(',')]
RISK_TEXT = {"0": "No Risk", "1": "Very Low Risk", "2": "Low Risk", "3": "Medium Risk", "4": "High Risk", "5": "Very High Risk"}

TYPES_IOPS_THROUGHPUT = ('gp3', 'gp3a') # Accept Iops and Throughput
TYPES_IOPS = ('io1', 'io2', 'io2a')     # Accept only Iops

ec2 = boto3.resource('ec2')
ec2_client = boto3.client('ec2')
co_client = boto3.client('compute-optimizer')
sns_client = boto3.client('sns')


def get_tag(tags, key):
    for tag in tags or []:
        if tag['Key'] == key:
            return tag['Value']
    return None


def describe_config(vol_type, iops, throughput):
    text = vol_type
    if iops is not None:
        text += " {} IOPS".format(iops)
    if throughput is not None:
        text += " {} MiB/s".format(throughput)
    return text


def select_option(options):
    # Options come sorted by rank: take the first one with an allowed type and an acceptable risk
    for option in options:
        if option['configuration'].get('volumeType', 'gp3') in EXCEPTIONS:
            continue
        if int(option['performanceRisk']) <= int(RISK):
            return option
    return None


def build_params(vol_id, config):
    new_type = config.get('volumeType', 'gp3')
    params = {'VolumeId': vol_id, 'VolumeType': new_type}
    if new_type in TYPES_IOPS_THROUGHPUT:
        params['Iops'] = int(config.get('volumeBaselineIOPS', 3000))
        params['Throughput'] = int(config.get('volumeBaselineThroughput', 125))
    elif new_type in TYPES_IOPS:
        params['Iops'] = int(config['volumeBaselineIOPS'])
    return params


def review_volume(vol, dry_run):
    # Returns (result, message). Result: changed, error, unchanged, no_option, skipped
    vol_id = vol['volumeArn'].split('/')[1]
    label = "EBS " + vol_id
    try:
        volume = ec2.Volume(vol_id)
        if volume.attachments:
            instance = ec2.Instance(volume.attachments[0]['InstanceId'])
            label = "Instance {}, EBS {}".format(get_tag(instance.tags, 'Name') or instance.id, vol_id)

        tag_value = get_tag(volume.tags, TAGBUSQUEDA)
        if tag_value is not None and tag_value.lower() == TAGVALOR.lower():
            return 'skipped', "{}: excluded by tag {}={}".format(label, TAGBUSQUEDA, tag_value)
        if volume.state != 'in-use':
            return 'skipped', "{}: volume state is {}".format(label, volume.state)

        option = select_option(vol.get('volumeRecommendationOptions', []))
        if option is None:
            return 'no_option', "{}: no option within the accepted risk and volume types".format(label)

        params = build_params(vol_id, option['configuration'])
        current = describe_config(volume.volume_type, volume.iops, volume.throughput)
        target = describe_config(params['VolumeType'], params.get('Iops'), params.get('Throughput'))
        label = "{}: {} -> {}".format(label, current, target)

        # Avoid modifying a volume that already has the recommended configuration
        if (volume.volume_type == params['VolumeType']
                and params.get('Iops', volume.iops) == volume.iops
                and params.get('Throughput', volume.throughput) == volume.throughput):
            return 'unchanged', "{}: already has this configuration".format(label)

        if not dry_run:
            ec2_client.modify_volume(**params)
        return 'changed', label

    except ClientError as e:
        error = e.response.get('Error', {})
        return 'error', "{} | {}: {} (RequestId: {})".format(
            label, error.get('Code', 'Unknown'), error.get('Message', str(e)),
            e.response.get('ResponseMetadata', {}).get('RequestId', '-'))
    except Exception as e:
        print(traceback.format_exc())
        return 'error', "{} | {}: {}".format(label, type(e).__name__, e)


def get_recommendations():
    params = {'filters': [{'name': 'Finding', 'values': ['NotOptimized']}]}
    while True:
        page = co_client.get_ebs_volume_recommendations(**params)
        yield from page['volumeRecommendations']
        if not page.get('nextToken'):
            break
        params['nextToken'] = page['nextToken']


def build_message(results, total, dry_run):
    lines = []
    if dry_run:
        lines += ["*** DRY RUN: no volume was modified ***", ""]
    lines += [
        "EBS volumes reviewed: {}".format(total),
        "  {}: {}".format("Would be changed" if dry_run else "Changes accepted", len(results['changed'])),
        "  Failed: {}".format(len(results['error'])),
        "  Already with the recommended configuration: {}".format(len(results['unchanged'])),
        "  No viable option: {}".format(len(results['no_option'])),
        "  Skipped (tag or state): {}".format(len(results['skipped'])),
        "",
        "Accepted risk threshold: {}".format(RISK_TEXT.get(RISK, RISK)),
    ]
    sections = [
        ('error', "FAILED"),
        ('changed', "WOULD BE CHANGED" if dry_run else "CHANGES ACCEPTED"),
        ('unchanged', "ALREADY WITH THE RECOMMENDED CONFIGURATION"),
        ('no_option', "NO VIABLE OPTION"),
    ]
    for key, title in sections:
        if results[key]:
            lines += ["", "{} ({})".format(title, len(results[key]))]
            lines += ["- " + message for message in results[key]]
    if any('VolumeLimitExceeded' in message for message in results['error']):
        lines += ["", "ACTION REQUIRED: an EBS storage quota was reached. Request an increase in "
                      "Service Quotas > Amazon Elastic Block Store (EBS) for the volume type shown in the error."]
    lines += ["", "Skipped volumes are detailed in the Lambda log."]
    return "\n".join(lines)


def lambda_handler(event, context):
    dry_run = isinstance(event, dict) and event.get('dry_run') is True
    results = {'changed': [], 'error': [], 'unchanged': [], 'no_option': [], 'skipped': []}
    log_text = {
        'changed': "[DRY RUN] Se modificaría" if dry_run else "Se modificó",
        'error': "ERROR al modificar",
        'unchanged': "Sin cambios",
        'no_option': "Sin opción viable",
        'skipped': "Omitido",
    }

    total = 0
    for vol in get_recommendations():
        total += 1
        result, message = review_volume(vol, dry_run)
        results[result].append(message)
        print("{} - {}".format(log_text[result], message))

    summary = {key: len(value) for key, value in results.items()}
    print("Resumen: total {} {}".format(total, json.dumps(summary)))
    print("Limite indicador de Riesgo: {}".format(RISK_TEXT.get(RISK, RISK)))

    if CORREO != "not@notify.me":
        subject = "{}AutoStorageOptimizer: {} changed, {} failed".format(
            "[DRY RUN] " if dry_run else "", len(results['changed']), len(results['error']))
        try:
            sns_client.publish(TopicArn=TOPIC, Subject=subject, Message=build_message(results, total, dry_run))
        except Exception as e:
            print("ERROR al enviar mensaje por SNS: {}: {}".format(type(e).__name__, e))

    return {
        'statusCode': 200,
        'body': json.dumps({'dry_run': dry_run, 'total': total, **summary})
    }
