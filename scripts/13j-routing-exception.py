"""Pure preparation/removal of one synthetic routing exception; no API writes."""
import copy

TAG='family-quota-controlled-source'


def prepare(template: dict, inbound_tags: list[str], outbound_tag: str, port: int) -> tuple[dict,dict]:
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError('INVALID_SOURCE_PORT')
    if len(inbound_tags)!=2 or len(set(inbound_tags))!=2 or not all(inbound_tags):
        raise ValueError('TWO_PILOT_INBOUNDS_REQUIRED')
    matches=[o for o in template.get('outbounds',[]) if o.get('tag')==outbound_tag]
    if len(matches)!=1 or matches[0].get('protocol')!='freedom':
        raise ValueError('EXISTING_DIRECT_OUTBOUND_REQUIRED')
    result=copy.deepcopy(template)
    rules=result.setdefault('routing',{}).setdefault('rules',[])
    if any(r.get('ruleTag')==TAG for r in rules):
        raise ValueError('EXCEPTION_ALREADY_EXISTS')
    rule={'ruleTag':TAG,'type':'field','user':['family-pilot-reserve'],
          'inboundTag':list(inbound_tags),'ip':['127.0.0.1/32'],'port':str(port),
          'network':'tcp','outboundTag':outbound_tag}
    rules.insert(0,rule)
    return result,copy.deepcopy(rule)


def remove(current: dict, expected: dict) -> dict:
    if expected.get('ruleTag')!=TAG:
        raise ValueError('INVALID_ROLLBACK_IDENTITY')
    result=copy.deepcopy(current)
    rules=result.get('routing',{}).get('rules',[])
    matches=[r for r in rules if r.get('ruleTag')==TAG]
    if len(matches)!=1 or matches[0]!=expected:
        raise ValueError('ROLLBACK_CONFLICT_REQUIRES_REVIEW')
    result['routing']['rules']=[r for r in rules if r.get('ruleTag')!=TAG]
    return result
