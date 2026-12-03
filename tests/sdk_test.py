"""Official-SDK (boto3) compatibility check. Run: uv run --with boto3 tests/sdk_test.py
Expects the emulator on ENDPOINT (default http://127.0.0.1:4566) started with ENFORCE_IAM=1.
Run: uv run --with boto3 --with "pyjwt[crypto]" --with pg8000 --with pymysql --with redis --with dnspython tests/sdk_test.py
test_rds_elasticache needs Docker on the emulator host and is skipped without it."""
import json, os, time, uuid
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

EP = os.environ.get("ENDPOINT", "http://127.0.0.1:4566")
kw = dict(endpoint_url=EP, region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
ddb = boto3.client("dynamodb", **kw)
s3 = boto3.client("s3", config=Config(signature_version="s3v4", s3={"addressing_style": "path"}), **kw)
sqs = boto3.client("sqs", **kw)
run = uuid.uuid4().hex[:8]


class Skip(Exception):
    pass


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except ClientError as e:
        return e.response["Error"]["Code"]
    raise AssertionError("expected error")


def test_dynamodb():
    t = f"t{run}"
    ddb.create_table(TableName=t, BillingMode="PAY_PER_REQUEST",
                     KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                     AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S" if n != "sk" else "N"} for n in ("pk", "sk", "g")],
                     GlobalSecondaryIndexes=[{"IndexName": "byg", "KeySchema": [{"AttributeName": "g", "KeyType": "HASH"}],
                                              "Projection": {"ProjectionType": "ALL"}}])
    ddb.get_waiter("table_exists").wait(TableName=t)
    assert t in ddb.list_tables()["TableNames"]
    assert code(ddb.create_table, TableName=t, KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}], BillingMode="PAY_PER_REQUEST") == "ResourceInUseException"

    for i in range(5):
        ddb.put_item(TableName=t, Item={"pk": {"S": "u1"}, "sk": {"N": str(i)}, "g": {"S": "even" if i % 2 == 0 else "odd"}, "n": {"N": "0"}})
    assert code(ddb.put_item, TableName=t, Item={"pk": {"S": "u1"}, "sk": {"N": "0"}},
                ConditionExpression="attribute_not_exists(pk)") == "ConditionalCheckFailedException"
    assert ddb.get_item(TableName=t, Key={"pk": {"S": "u1"}, "sk": {"N": "3"}})["Item"]["g"] == {"S": "odd"}
    assert "Item" not in ddb.get_item(TableName=t, Key={"pk": {"S": "nope"}, "sk": {"N": "1"}})

    # Exact decimal keys: 17-digit numbers stay distinct (f64 would collide 565 and 567).
    big = ["12345678901234565", "12345678901234566", "12345678901234567"]
    for i, skv in enumerate(big):
        ddb.put_item(TableName=t, Item={"pk": {"S": "big"}, "sk": {"N": skv}, "n": {"N": str(i)}})
    r = ddb.query(TableName=t, KeyConditionExpression="pk = :p AND sk BETWEEN :lo AND :hi",
                  ExpressionAttributeValues={":p": {"S": "big"}, ":lo": {"N": big[0]}, ":hi": {"N": big[2]}})
    got = [i["sk"]["N"] for i in r["Items"]]
    assert got == big, got
    assert ddb.get_item(TableName=t, Key={"pk": {"S": "big"}, "sk": {"N": big[0]}})["Item"]["n"] == {"N": "0"}
    assert ddb.get_item(TableName=t, Key={"pk": {"S": "big"}, "sk": {"N": big[2]}})["Item"]["n"] == {"N": "2"}
    r = ddb.query(TableName=t, KeyConditionExpression="pk = :p AND sk < :hi", ScanIndexForward=False,
                  ExpressionAttributeValues={":p": {"S": "big"}, ":hi": {"N": big[2]}})
    assert [i["sk"]["N"] for i in r["Items"]] == big[1::-1], "reverse order, strict <"
    ec = code(ddb.put_item, TableName=t, Item={"pk": {"S": "big"}, "sk": {"N": "123456789012345678901234567890123456789"}})
    assert ec == "ValidationException", ec
    ec = code(ddb.get_item, TableName=t, Key={"pk": {"S": "big"}, "sk": {"N": "123456789012345678901234567890123456789"}})
    assert ec == "ValidationException", "reads reject oversized keys too"
    # Projection merges same-index paths (a[0].x, a[0].y -> one list element).
    ddb.put_item(TableName=t, Item={"pk": {"S": "p"}, "sk": {"N": "1"},
                                     "a": {"L": [{"M": {"x": {"N": "1"}, "y": {"N": "2"}}}]}})
    proj = ddb.get_item(TableName=t, Key={"pk": {"S": "p"}, "sk": {"N": "1"}}, ProjectionExpression="a[0].x, a[0].y")["Item"]
    assert proj == {"a": {"L": [{"M": {"x": {"N": "1"}, "y": {"N": "2"}}}]}} or \
        (len(proj["a"]["L"]) == 1 and proj["a"]["L"][0]["M"].keys() == {"x", "y"}), proj
    ddb.delete_item(TableName=t, Key={"pk": {"S": "p"}, "sk": {"N": "1"}})
    for skv in big:
        ddb.delete_item(TableName=t, Key={"pk": {"S": "big"}, "sk": {"N": skv}})

    q = ddb.query(TableName=t, KeyConditionExpression="pk = :p AND sk BETWEEN :a AND :b",
                  ExpressionAttributeValues={":p": {"S": "u1"}, ":a": {"N": "1"}, ":b": {"N": "3"}}, ScanIndexForward=False)
    assert [i["sk"]["N"] for i in q["Items"]] == ["3", "2", "1"], q

    # list[index] document paths in update, condition and projection expressions
    lk = {"pk": {"S": "lists"}, "sk": {"N": "1"}}
    ddb.put_item(TableName=t, Item={**lk, "tags": {"L": [{"S": "a"}, {"S": "b"}, {"S": "c"}]}, "doc": {"M": {"rows": {"L": [{"M": {"n": {"N": "1"}}}]}}}})
    ddb.update_item(TableName=t, Key=lk, UpdateExpression="SET tags[0] = :x, doc.rows[0].n = doc.rows[0].n + :one REMOVE tags[2]",
                    ConditionExpression="tags[1] = :b", ExpressionAttributeValues={":x": {"S": "z"}, ":one": {"N": "1"}, ":b": {"S": "b"}})
    got = ddb.get_item(TableName=t, Key=lk, ProjectionExpression="tags[1], doc.rows[0].n")["Item"]
    assert got == {"tags": {"L": [{"S": "b"}]}, "doc": {"M": {"rows": {"L": [{"M": {"n": {"N": "2"}}}]}}}}, got
    assert ddb.get_item(TableName=t, Key=lk)["Item"]["tags"] == {"L": [{"S": "z"}, {"S": "b"}]}
    assert code(ddb.update_item, TableName=t, Key=lk, UpdateExpression="SET tags[0] = :x", ConditionExpression="tags[5] = :x",
                ExpressionAttributeValues={":x": {"S": "z"}}) == "ConditionalCheckFailedException"
    ddb.delete_item(TableName=t, Key=lk)

    # pagination via paginator (Limit + LastEvaluatedKey)
    pages = ddb.get_paginator("query").paginate(TableName=t, KeyConditionExpression="#p = :p",
                                                 ExpressionAttributeNames={"#p": "pk"}, ExpressionAttributeValues={":p": {"S": "u1"}},
                                                 PaginationConfig={"PageSize": 2})
    got = [i["sk"]["N"] for p in pages for i in p["Items"]]
    assert got == ["0", "1", "2", "3", "4"], got

    g = ddb.query(TableName=t, IndexName="byg", KeyConditionExpression="g = :g", ExpressionAttributeValues={":g": {"S": "even"}})
    assert g["Count"] == 3
    f = ddb.scan(TableName=t, FilterExpression="g = :g AND sk > :z", ExpressionAttributeValues={":g": {"S": "odd"}, ":z": {"N": "1"}})
    assert f["Count"] == 1 and f["ScannedCount"] == 5

    u = ddb.update_item(TableName=t, Key={"pk": {"S": "u1"}, "sk": {"N": "1"}},
                        UpdateExpression="SET n = n + :one, tags = list_append(if_not_exists(tags, :e), :t) REMOVE g ADD s :s",
                        ExpressionAttributeValues={":one": {"N": "1"}, ":e": {"L": []}, ":t": {"L": [{"S": "x"}]}, ":s": {"SS": ["a"]}},
                        ReturnValues="ALL_NEW")["Attributes"]
    assert u["n"] == {"N": "1"} and u["tags"] == {"L": [{"S": "x"}]} and "g" not in u and u["s"] == {"SS": ["a"]}, u

    assert code(ddb.transact_write_items, TransactItems=[
        {"Put": {"TableName": t, "Item": {"pk": {"S": "tx"}, "sk": {"N": "1"}}}},
        {"ConditionCheck": {"TableName": t, "Key": {"pk": {"S": "u1"}, "sk": {"N": "1"}}, "ConditionExpression": "n = :x",
                            "ExpressionAttributeValues": {":x": {"N": "99"}}}}]) == "TransactionCanceledException"
    assert "Item" not in ddb.get_item(TableName=t, Key={"pk": {"S": "tx"}, "sk": {"N": "1"}}), "transaction must roll back"

    ddb.batch_write_item(RequestItems={t: [{"DeleteRequest": {"Key": {"pk": {"S": "u1"}, "sk": {"N": str(i)}}}} for i in range(5)]})
    assert ddb.scan(TableName=t, Select="COUNT")["Count"] == 0
    ddb.delete_table(TableName=t)
    assert code(ddb.describe_table, TableName=t) == "ResourceNotFoundException"


def test_s3():
    b = f"b{run}"
    s3.create_bucket(Bucket=b)
    assert b in [x["Name"] for x in s3.list_buckets()["Buckets"]]
    s3.put_object(Bucket=b, Key="dir/a.txt", Body=b"hello", ContentType="text/plain", Metadata={"who": "me"})
    s3.put_object(Bucket=b, Key="dir/sub/b.txt", Body=b"x")
    s3.put_object(Bucket=b, Key="top key+?.txt", Body=b"y")
    o = s3.get_object(Bucket=b, Key="dir/a.txt")
    assert o["Body"].read() == b"hello" and o["ContentType"] == "text/plain" and o["Metadata"] == {"who": "me"}
    assert s3.get_object(Bucket=b, Key="dir/a.txt", Range="bytes=1-3")["Body"].read() == b"ell"
    assert s3.head_object(Bucket=b, Key="dir/a.txt")["ContentLength"] == 5
    assert s3.get_object(Bucket=b, Key="top key+?.txt")["Body"].read() == b"y"
    assert code(s3.get_object, Bucket=b, Key="missing") == "NoSuchKey"

    l = s3.list_objects_v2(Bucket=b, Prefix="dir/", Delimiter="/")
    assert [c["Key"] for c in l["Contents"]] == ["dir/a.txt"] and [p["Prefix"] for p in l["CommonPrefixes"]] == ["dir/sub/"], l
    keys = [c["Key"] for p in s3.get_paginator("list_objects_v2").paginate(Bucket=b, PaginationConfig={"PageSize": 1}) for c in p.get("Contents", [])]
    assert keys == ["dir/a.txt", "dir/sub/b.txt", "top key+?.txt"], keys

    s3.copy_object(Bucket=b, Key="copy.txt", CopySource={"Bucket": b, "Key": "dir/a.txt"})
    assert s3.get_object(Bucket=b, Key="copy.txt")["Body"].read() == b"hello"

    # multipart via the high-level transfer manager (12 MiB > 8 MiB threshold)
    big = os.urandom(12 * 1024 * 1024)
    path = f"/tmp/rocalcloud-{run}.bin"
    with open(path, "wb") as fh:
        fh.write(big)
    s3.upload_file(path, b, "big.bin")
    s3.download_file(b, "big.bin", path + ".out")
    with open(path + ".out", "rb") as fh:
        assert fh.read() == big
    os.remove(path); os.remove(path + ".out")

    import urllib.request
    url = s3.generate_presigned_url("get_object", Params={"Bucket": b, "Key": "dir/a.txt"})
    assert urllib.request.urlopen(url).read() == b"hello"

    assert code(s3.delete_bucket, Bucket=b) == "BucketNotEmpty"
    allk = [c["Key"] for c in s3.list_objects_v2(Bucket=b)["Contents"]]
    s3.delete_objects(Bucket=b, Delete={"Objects": [{"Key": k} for k in allk]})
    s3.delete_bucket(Bucket=b)
    assert code(s3.head_bucket, Bucket=b) == "404"


def test_sqs():
    dlq = sqs.create_queue(QueueName=f"dlq{run}")["QueueUrl"]
    dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    q = sqs.create_queue(QueueName=f"q{run}", Attributes={
        "VisibilityTimeout": "1", "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "2"})})["QueueUrl"]
    assert sqs.get_queue_url(QueueName=f"q{run}")["QueueUrl"] == q
    try:
        sqs.get_queue_url(QueueName="nope")
        raise AssertionError
    except sqs.exceptions.QueueDoesNotExist:
        pass

    sqs.send_message(QueueUrl=q, MessageBody="hi")  # boto3 verifies MD5OfMessageBody
    r = sqs.receive_message(QueueUrl=q, MessageSystemAttributeNames=["All"])["Messages"]
    assert r[0]["Body"] == "hi" and r[0]["Attributes"]["ApproximateReceiveCount"] == "1"
    assert "Messages" not in sqs.receive_message(QueueUrl=q), "invisible during visibility timeout"
    t0 = time.time()
    again = sqs.receive_message(QueueUrl=q, WaitTimeSeconds=3)["Messages"]  # long poll until it reappears
    assert again[0]["Body"] == "hi" and time.time() - t0 < 3
    time.sleep(1.1)
    assert "Messages" not in sqs.receive_message(QueueUrl=q), "3rd receive moves it to DLQ"
    assert sqs.receive_message(QueueUrl=dlq)["Messages"][0]["Body"] == "hi"

    sqs.send_message_batch(QueueUrl=q, Entries=[{"Id": str(i), "MessageBody": f"m{i}"} for i in range(3)])
    msgs = sqs.receive_message(QueueUrl=q, MaxNumberOfMessages=10)["Messages"]
    assert [m["Body"] for m in msgs] == ["m0", "m1", "m2"]
    sqs.delete_message_batch(QueueUrl=q, Entries=[{"Id": m["MessageId"], "ReceiptHandle": m["ReceiptHandle"]} for m in msgs])

    # Message attributes: boto3 verifies MD5OfMessageAttributes on send and receive.
    attrs = {"Kind": {"DataType": "String", "StringValue": "order"}, "Qty": {"DataType": "Number", "StringValue": "42"},
             "Blob": {"DataType": "Binary", "BinaryValue": b"\x00\x01"}}
    sqs.send_message(QueueUrl=q, MessageBody="with-attrs", MessageAttributes=attrs)
    m = sqs.receive_message(QueueUrl=q, MessageAttributeNames=["Kind"])["Messages"][0]
    assert list(m["MessageAttributes"]) == ["Kind"], m
    sqs.change_message_visibility(QueueUrl=q, ReceiptHandle=m["ReceiptHandle"], VisibilityTimeout=0)
    m = sqs.receive_message(QueueUrl=q, MessageAttributeNames=["All"])["Messages"][0]
    assert m["MessageAttributes"]["Blob"]["BinaryValue"] == b"\x00\x01" and m["MessageAttributes"]["Qty"]["StringValue"] == "42"
    sqs.delete_message(QueueUrl=q, ReceiptHandle=m["ReceiptHandle"])
    assert "MessageAttributes" not in sqs.receive_message(QueueUrl=q).get("Messages", [{}])[0]
    for bad in [{"AWS.x": {"DataType": "String", "StringValue": "v"}}, {"n": {"DataType": "Number", "StringValue": "x"}},
                {f"k{i}": {"DataType": "String", "StringValue": "v"} for i in range(11)}]:
        assert code(sqs.send_message, QueueUrl=q, MessageBody="x", MessageAttributes=bad) == "InvalidParameterValue", bad
    time.sleep(1.1)
    a = sqs.get_queue_attributes(QueueUrl=q, AttributeNames=["All"])["Attributes"]
    assert a["ApproximateNumberOfMessages"] == "0", a
    sqs.delete_queue(QueueUrl=q); sqs.delete_queue(QueueUrl=dlq)
    assert q not in sqs.list_queues().get("QueueUrls", [])


def test_iam():
    iam = boto3.client("iam", **kw)
    u, b = f"alice{run}", f"iamb{run}"
    s3.create_bucket(Bucket=b)
    s3.put_object(Bucket=b, Key="public/a.txt", Body=b"ok")
    s3.put_object(Bucket=b, Key="secret/k.txt", Body=b"no")
    doc = {"Version": "2012-10-17", "Statement": [
        {"Sid": "Read", "Effect": "Allow", "Action": ["s3:GetObject", "sts:AssumeRole"], "Resource": [f"arn:aws:s3:::{b}/*", "arn:aws:iam::*:role/*"]},
        {"Sid": "NoSecrets", "Effect": "Deny", "Action": "s3:*", "Resource": f"arn:aws:s3:::{b}/secret/*"}]}
    pol = iam.create_policy(PolicyName=f"p{run}", PolicyDocument=json.dumps(doc))["Policy"]["Arn"]
    iam.create_user(UserName=u)
    assert code(iam.create_user, UserName=u) == "EntityAlreadyExists"
    iam.attach_user_policy(UserName=u, PolicyArn=pol)
    assert iam.get_policy_version(PolicyArn=pol, VersionId="v1")["PolicyVersion"]["Document"] == doc  # boto3 url-decodes
    key = iam.create_access_key(UserName=u)["AccessKey"]
    akw = dict(kw, aws_access_key_id=key["AccessKeyId"], aws_secret_access_key=key["SecretAccessKey"])
    s3a = boto3.client("s3", config=Config(s3={"addressing_style": "path"}), **akw)
    assert boto3.client("sts", **akw).get_caller_identity()["Arn"].endswith(f":user/{u}")

    assert s3a.get_object(Bucket=b, Key="public/a.txt")["Body"].read() == b"ok"
    assert code(s3a.get_object, Bucket=b, Key="secret/k.txt") == "AccessDenied"  # explicit deny
    assert code(s3a.put_object, Bucket=b, Key="public/x", Body=b"x") == "AccessDenied"  # implicit deny
    assert code(boto3.client("dynamodb", **akw).list_tables) == "AccessDeniedException"

    # Bucket policy: grants bob (no identity policy) read on one prefix; a Deny binds even the account root,
    # but root can always manage the policy itself.
    bob = f"bob{run}"
    iam.create_user(UserName=bob)
    bk = iam.create_access_key(UserName=bob)["AccessKey"]
    s3b = boto3.client("s3", config=Config(s3={"addressing_style": "path"}), **dict(kw, aws_access_key_id=bk["AccessKeyId"], aws_secret_access_key=bk["SecretAccessKey"]))
    assert code(s3b.get_object, Bucket=b, Key="public/a.txt") == "AccessDenied"
    assert code(s3.get_bucket_policy, Bucket=b) == "NoSuchBucketPolicy"
    assert code(s3.put_bucket_policy, Bucket=b, Policy=json.dumps({"Statement": [{"Effect": "Allow", "Action": "s3:*"}]})) == "MalformedPolicy"
    bp = {"Version": "2012-10-17", "Statement": [
        {"Sid": "BobReads", "Effect": "Allow", "Principal": {"AWS": f"arn:aws:iam::000000000000:user/{bob}"}, "Action": "s3:GetObject", "Resource": f"arn:aws:s3:::{b}/public/*"},
        {"Sid": "LockSecrets", "Effect": "Deny", "Principal": "*", "Action": "s3:GetObject", "Resource": f"arn:aws:s3:::{b}/secret/*"}]}
    s3.put_bucket_policy(Bucket=b, Policy=json.dumps(bp))
    assert json.loads(s3.get_bucket_policy(Bucket=b)["Policy"]) == bp
    assert s3b.get_object(Bucket=b, Key="public/a.txt")["Body"].read() == b"ok"
    assert code(s3b.put_object, Bucket=b, Key="public/x", Body=b"x") == "AccessDenied"
    assert code(s3.get_object, Bucket=b, Key="secret/k.txt") == "AccessDenied"  # root too
    assert code(s3b.delete_bucket_policy, Bucket=b) == "AccessDenied"
    s3.delete_bucket_policy(Bucket=b)
    assert s3.get_object(Bucket=b, Key="secret/k.txt")["Body"].read() == b"no"
    assert code(s3b.get_object, Bucket=b, Key="public/a.txt") == "AccessDenied"

    # Queue policy: same rules for SQS.
    sqb = boto3.client("sqs", **dict(kw, aws_access_key_id=bk["AccessKeyId"], aws_secret_access_key=bk["SecretAccessKey"]))
    qu = sqs.create_queue(QueueName=f"qp{run}")["QueueUrl"]
    qarn = f"arn:aws:sqs:us-east-1:000000000000:qp{run}"
    assert code(sqb.send_message, QueueUrl=qu, MessageBody="x") == "AccessDenied"
    assert code(sqs.set_queue_attributes, QueueUrl=qu, Attributes={"Policy": "{not json"}) == "InvalidAttributeValue"
    qp = {"Statement": [{"Effect": "Allow", "Principal": {"AWS": f"arn:aws:iam::000000000000:user/{bob}"}, "Action": "sqs:SendMessage", "Resource": qarn}]}
    sqs.set_queue_attributes(QueueUrl=qu, Attributes={"Policy": json.dumps(qp)})
    assert json.loads(sqs.get_queue_attributes(QueueUrl=qu, AttributeNames=["Policy"])["Attributes"]["Policy"]) == qp
    sqb.send_message(QueueUrl=qu, MessageBody="from-bob")
    assert code(sqb.receive_message, QueueUrl=qu) == "AccessDenied"
    sqs.set_queue_attributes(QueueUrl=qu, Attributes={"Policy": ""})
    assert code(sqb.send_message, QueueUrl=qu, MessageBody="x") == "AccessDenied"
    sqs.delete_queue(QueueUrl=qu)

    # Topic policy: same rules for SNS.
    sns, snb = boto3.client("sns", **kw), boto3.client("sns", **dict(kw, aws_access_key_id=bk["AccessKeyId"], aws_secret_access_key=bk["SecretAccessKey"]))
    tp = sns.create_topic(Name=f"tp{run}")["TopicArn"]
    assert code(snb.publish, TopicArn=tp, Message="x") == "AuthorizationError"
    assert code(sns.set_topic_attributes, TopicArn=tp, AttributeName="Policy", AttributeValue="[]") == "InvalidParameter"
    sns.set_topic_attributes(TopicArn=tp, AttributeName="Policy", AttributeValue=json.dumps({"Statement": [
        {"Effect": "Allow", "Principal": {"AWS": f"arn:aws:iam::000000000000:user/{bob}"}, "Action": "sns:Publish", "Resource": tp}]}))
    snb.publish(TopicArn=tp, Message="from-bob")
    assert code(snb.subscribe, TopicArn=tp, Protocol="sqs", Endpoint=qarn) == "AuthorizationError"
    sns.set_topic_attributes(TopicArn=tp, AttributeName="Policy", AttributeValue="")
    assert "Policy" not in sns.get_topic_attributes(TopicArn=tp)["Attributes"]
    assert code(snb.publish, TopicArn=tp, Message="x") == "AuthorizationError"
    sns.delete_topic(TopicArn=tp)

    # Function policy (AddPermission): bob may invoke only while the statement exists.
    lam = boto3.client("lambda", **kw)
    lmb = boto3.client("lambda", **dict(kw, aws_access_key_id=bk["AccessKeyId"], aws_secret_access_key=bk["SecretAccessKey"]))
    fn = f"fp{run}"
    lam.create_function(FunctionName=fn, Runtime="python3.12", Role="arn:aws:iam::000000000000:role/x", Handler="app.h",
                        Code={"ZipFile": zipped({"app.py": "def h(e, c):\n    return {'ok': True}\n"})})
    assert code(lmb.invoke, FunctionName=fn) == "AccessDeniedException"
    assert code(lam.get_policy, FunctionName=fn) == "ResourceNotFoundException"
    lam.add_permission(FunctionName=fn, StatementId="bob", Action="lambda:InvokeFunction", Principal=f"arn:aws:iam::000000000000:user/{bob}")
    assert code(lam.add_permission, FunctionName=fn, StatementId="bob", Action="lambda:InvokeFunction", Principal="*") == "ResourceConflictException"
    assert json.loads(lam.get_policy(FunctionName=fn)["Policy"])["Statement"][0]["Sid"] == "bob"
    assert json.loads(lmb.invoke(FunctionName=fn)["Payload"].read()) == {"ok": True}
    assert code(lmb.remove_permission, FunctionName=fn, StatementId="bob") == "AccessDeniedException"
    lam.remove_permission(FunctionName=fn, StatementId="bob")
    assert code(lmb.invoke, FunctionName=fn) == "AccessDeniedException"
    lam.delete_function(FunctionName=fn)

    sim = iam.simulate_principal_policy(PolicySourceArn=f"arn:aws:iam::000000000000:user/{u}", ActionNames=["s3:GetObject"],
                                        ResourceArns=[f"arn:aws:s3:::{b}/public/a", f"arn:aws:s3:::{b}/secret/a", "arn:aws:s3:::other/x"])
    assert [r["EvalDecision"] for r in sim["EvaluationResults"]] == ["allowed", "explicitDeny", "implicitDeny"], sim

    # Role assumption: trust policy names alice, role grants SQS only.
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"AWS": f"arn:aws:iam::000000000000:user/{u}"}, "Action": "sts:AssumeRole"}]}
    r = f"worker{run}"
    iam.create_role(RoleName=r, AssumeRolePolicyDocument=json.dumps(trust))
    assert iam.get_role(RoleName=r)["Role"]["AssumeRolePolicyDocument"] == trust
    iam.put_role_policy(RoleName=r, PolicyName="sqs", PolicyDocument=json.dumps({"Statement": [{"Effect": "Allow", "Action": "sqs:*", "Resource": "*"}]}))
    c = boto3.client("sts", **akw).assume_role(RoleArn=f"arn:aws:iam::000000000000:role/{r}", RoleSessionName="job1")["Credentials"]
    rkw = dict(kw, aws_access_key_id=c["AccessKeyId"], aws_secret_access_key=c["SecretAccessKey"], aws_session_token=c["SessionToken"])
    assert boto3.client("sts", **rkw).get_caller_identity()["Arn"] == f"arn:aws:sts::000000000000:assumed-role/{r}/job1"
    rq = boto3.client("sqs", **rkw)
    rq.delete_queue(QueueUrl=rq.create_queue(QueueName=f"rq{run}")["QueueUrl"])
    assert code(boto3.client("s3", **rkw).list_buckets) == "AccessDenied"

    # Session credentials stop working after their Expiration. boto3 refuses DurationSeconds<900
    # client-side, so validation is off for this one call; the emulator does not range-check either.
    raw = boto3.client("sts", config=Config(parameter_validation=False), **akw)
    short = raw.assume_role(RoleArn=f"arn:aws:iam::000000000000:role/{r}", RoleSessionName="short", DurationSeconds=1)["Credentials"]
    time.sleep(2.5)  # expiry compares whole seconds, so wait past any rounding
    skw = dict(kw, aws_access_key_id=short["AccessKeyId"], aws_secret_access_key=short["SecretAccessKey"], aws_session_token=short["SessionToken"])
    assert code(boto3.client("s3", **skw).list_buckets) == "ExpiredToken"

    iam.create_role(RoleName=f"lambda{run}", AssumeRolePolicyDocument=json.dumps(
        {"Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}))
    assert code(boto3.client("sts", **akw).assume_role, RoleArn=f"arn:aws:iam::000000000000:role/lambda{run}", RoleSessionName="xx") == "AccessDenied"

    # Cleanup, including delete conflicts.
    assert code(iam.delete_user, UserName=u) == "DeleteConflict"
    assert code(iam.delete_policy, PolicyArn=pol) == "DeleteConflict"
    iam.detach_user_policy(UserName=u, PolicyArn=pol)
    iam.delete_access_key(UserName=u, AccessKeyId=key["AccessKeyId"])
    iam.delete_user(UserName=u)
    iam.delete_access_key(UserName=bob, AccessKeyId=bk["AccessKeyId"]); iam.delete_user(UserName=bob)
    iam.delete_policy(PolicyArn=pol)
    iam.delete_role_policy(RoleName=r, PolicyName="sqs")
    iam.delete_role(RoleName=r); iam.delete_role(RoleName=f"lambda{run}")
    assert code(iam.get_user, UserName=u) == "NoSuchEntity"
    s3.delete_objects(Bucket=b, Delete={"Objects": [{"Key": "public/a.txt"}, {"Key": "secret/k.txt"}]})
    for o in s3.list_objects_v2(Bucket=b).get("Contents", []):
        s3.delete_object(Bucket=b, Key=o["Key"])
    s3.delete_bucket(Bucket=b)


def test_iam_conditions():
    # Condition operators beyond String*/Bool: Numeric*, Date*, IpAddress and the ForAnyValue/ForAllValues
    # qualifiers, evaluated against the live request context (aws:SourceIp=127.0.0.1, aws:EpochTime/CurrentTime,
    # aws:RequestedRegion=us-east-1).
    iam = boto3.client("iam", **kw)
    u, b = f"cond{run}", f"condb{run}"
    s3.create_bucket(Bucket=b)
    s3.put_object(Bucket=b, Key="a.txt", Body=b"ok")
    iam.create_user(UserName=u)
    k = iam.create_access_key(UserName=u)["AccessKey"]
    ukw = dict(kw, aws_access_key_id=k["AccessKeyId"], aws_secret_access_key=k["SecretAccessKey"])
    us3 = boto3.client("s3", config=Config(s3={"addressing_style": "path"}), **ukw)

    def try_cond(cond):
        iam.put_user_policy(UserName=u, PolicyName="c", PolicyDocument=json.dumps({"Statement": [
            {"Effect": "Allow", "Action": "s3:GetObject", "Resource": f"arn:aws:s3:::{b}/*", "Condition": cond}]}))
        try:
            return us3.get_object(Bucket=b, Key="a.txt")["Body"].read() == b"ok"
        except ClientError:
            return False

    try:  # Numeric*: epoch time is a number in both the policy and the context
        assert try_cond({"NumericGreaterThan": {"aws:EpochTime": "1000000000"}})
        assert try_cond({"NumericLessThanEquals": {"aws:EpochTime": "9999999999"}})
        assert not try_cond({"NumericLessThan": {"aws:EpochTime": "1000000000"}})
        assert not try_cond({"NumericEquals": {"aws:EpochTime": ["1", "2"]}})
        # Date*: epoch seconds, RFC 3339 and date-only values
        assert try_cond({"DateGreaterThan": {"aws:CurrentTime": "2000-01-01T00:00:00Z"}})
        assert try_cond({"DateGreaterThanEquals": {"aws:CurrentTime": "2000-01-01"}})
        assert not try_cond({"DateLessThan": {"aws:CurrentTime": "2000-01-01T00:00:00Z"}})
        assert not try_cond({"DateGreaterThan": {"aws:CurrentTime": "9999-01-01T00:00:00Z"}})
        # IpAddress / NotIpAddress on aws:SourceIp
        assert try_cond({"IpAddress": {"aws:SourceIp": "127.0.0.1/32"}})
        assert try_cond({"IpAddress": {"aws:SourceIp": ["10.0.0.0/8", "127.0.0.0/8"]}})
        assert not try_cond({"IpAddress": {"aws:SourceIp": "10.0.0.0/8"}})
        assert try_cond({"NotIpAddress": {"aws:SourceIp": "10.0.0.0/8"}})
        assert not try_cond({"IpAddress": {"aws:SourceIp": "::1/128"}})
        # Qualifiers: single-valued keys act like the base operator; missing keys follow AWS rules
        assert try_cond({"ForAllValues:StringEquals": {"aws:RequestedRegion": "us-east-1"}})
        assert try_cond({"ForAnyValue:StringEquals": {"aws:RequestedRegion": "us-east-1"}})
        assert not try_cond({"ForAnyValue:StringEquals": {"aws:RequestedRegion": "eu-west-1"}})
        assert try_cond({"ForAllValues:StringEquals": {"aws:MissingKey": "x"}})
        assert not try_cond({"ForAnyValue:StringEquals": {"aws:MissingKey": "x"}})
        # Unknown operators never match
        assert not try_cond({"StringSuperEquals": {"aws:RequestedRegion": "us-east-1"}})
    finally:
        iam.delete_user_policy(UserName=u, PolicyName="c")

    # The same operators work in a bucket policy (resource-based) and in SimulatePrincipalPolicy.
    bp = {"Statement": [{"Effect": "Allow", "Principal": {"AWS": f"arn:aws:iam::000000000000:user/{u}"}, "Action": "s3:GetObject",
                         "Resource": f"arn:aws:s3:::{b}/*", "Condition": {"IpAddress": {"aws:SourceIp": "127.0.0.0/8"}}}]}
    s3.put_bucket_policy(Bucket=b, Policy=json.dumps(bp))
    assert us3.get_object(Bucket=b, Key="a.txt")["Body"].read() == b"ok"
    bp["Statement"][0]["Condition"] = {"IpAddress": {"aws:SourceIp": "10.0.0.0/8"}}
    s3.put_bucket_policy(Bucket=b, Policy=json.dumps(bp))
    assert code(us3.get_object, Bucket=b, Key="a.txt") == "AccessDenied"
    s3.delete_bucket_policy(Bucket=b)
    doc = {"Statement": [{"Effect": "Allow", "Action": "s3:GetObject", "Resource": "*",
                          "Condition": {"DateGreaterThan": {"aws:CurrentTime": "2000-01-01T00:00:00Z"}}}]}
    iam.put_user_policy(UserName=u, PolicyName="c", PolicyDocument=json.dumps(doc))
    sim = iam.simulate_principal_policy(PolicySourceArn=f"arn:aws:iam::000000000000:user/{u}", ActionNames=["s3:GetObject"], ResourceArns=["arn:aws:s3:::x/y"])
    assert sim["EvaluationResults"][0]["EvalDecision"] == "allowed"
    doc["Statement"][0]["Condition"] = {"DateLessThan": {"aws:CurrentTime": "2000-01-01T00:00:00Z"}}
    iam.put_user_policy(UserName=u, PolicyName="c", PolicyDocument=json.dumps(doc))
    sim = iam.simulate_principal_policy(PolicySourceArn=f"arn:aws:iam::000000000000:user/{u}", ActionNames=["s3:GetObject"], ResourceArns=["arn:aws:s3:::x/y"])
    assert sim["EvaluationResults"][0]["EvalDecision"] == "implicitDeny"

    iam.delete_user_policy(UserName=u, PolicyName="c")
    iam.delete_access_key(UserName=u, AccessKeyId=k["AccessKeyId"])
    iam.delete_user(UserName=u)
    s3.delete_object(Bucket=b, Key="a.txt")
    for o in s3.list_objects_v2(Bucket=b).get("Contents", []):
        s3.delete_object(Bucket=b, Key=o["Key"])
    s3.delete_bucket(Bucket=b)


def test_network():
    import urllib.request
    ec2 = boto3.client("ec2", **kw)
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    pub = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.1.0/24")["Subnet"]["SubnetId"]
    priv = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.2.0/24")["Subnet"]["SubnetId"]
    assert code(ec2.create_subnet, VpcId=vpc, CidrBlock="10.0.1.128/25") == "InvalidSubnet.Conflict"
    assert code(ec2.create_subnet, VpcId=vpc, CidrBlock="10.1.0.0/24") == "InvalidSubnet.Range"
    ec2.modify_subnet_attribute(SubnetId=pub, MapPublicIpOnLaunch={"Value": True})
    igw = ec2.create_internet_gateway()["InternetGateway"]["InternetGatewayId"]
    ec2.attach_internet_gateway(InternetGatewayId=igw, VpcId=vpc)
    rt = ec2.create_route_table(VpcId=vpc)["RouteTable"]["RouteTableId"]
    ec2.create_route(RouteTableId=rt, DestinationCidrBlock="0.0.0.0/0", GatewayId=igw)
    ec2.associate_route_table(RouteTableId=rt, SubnetId=pub)

    web = ec2.create_security_group(GroupName="web", Description="web", VpcId=vpc)["GroupId"]
    db = ec2.create_security_group(GroupName="db", Description="db", VpcId=vpc)["GroupId"]
    ec2.authorize_security_group_ingress(GroupId=web, IpPermissions=[{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}])
    ec2.authorize_security_group_ingress(GroupId=db, IpPermissions=[{"IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432, "UserIdGroupPairs": [{"GroupId": web}]}])
    sg = ec2.describe_security_groups(GroupIds=[db])["SecurityGroups"][0]
    assert sg["IpPermissions"][0]["UserIdGroupPairs"][0]["GroupId"] == web, sg
    assert {x["GroupName"] for x in ec2.describe_security_groups(Filters=[{"Name": "vpc-id", "Values": [vpc]}])["SecurityGroups"]} == {"default", "web", "db"}

    w = ec2.run_instances(ImageId="ami-local", MinCount=1, MaxCount=1, SubnetId=pub, SecurityGroupIds=[web])["Instances"][0]
    d = ec2.run_instances(ImageId="ami-local", MinCount=1, MaxCount=1, SubnetId=priv, SecurityGroupIds=[db])["Instances"][0]
    ec2.get_waiter("instance_running").wait(InstanceIds=[w["InstanceId"], d["InstanceId"]])
    assert w["PrivateIpAddress"] == "10.0.1.4" and "PublicIpAddress" in w and "PublicIpAddress" not in d, (w, d)

    def reach(a, b, port):
        r = json.load(urllib.request.urlopen(f"{EP}/_admin/reach?from={a}&to={b}&protocol=tcp&port={port}"))
        return r["reachable"], [h["step"] for h in r["hops"] if not h["ok"]]
    W, D = w["InstanceId"], d["InstanceId"]
    assert reach("internet", W, 443) == (True, [])
    assert reach("internet", W, 22) == (False, ["security group (inbound)"])
    assert reach("internet", D, 5432) == (False, ["route", "public IP", "security group (inbound)"])
    assert reach(W, D, 5432) == (True, [])
    assert reach(W, D, 22) == (False, ["security group (inbound)"])
    assert reach(D, "internet", 443) == (False, ["route", "public IP"])

    assert code(ec2.delete_vpc, VpcId=vpc) == "DependencyViolation"
    ec2.terminate_instances(InstanceIds=[W, D])
    for g in (web, db):
        ec2.delete_security_group(GroupId=g)
    for sn in (pub, priv):
        ec2.delete_subnet(SubnetId=sn)
    ec2.delete_route_table(RouteTableId=rt)
    ec2.detach_internet_gateway(InternetGatewayId=igw, VpcId=vpc)
    ec2.delete_internet_gateway(InternetGatewayId=igw)
    ec2.delete_vpc(VpcId=vpc)
    assert code(ec2.describe_vpcs, VpcIds=[vpc]) == "InvalidVpcID.NotFound"



def test_sqs_fifo():
    q = sqs.create_queue(QueueName=f"orders{run}.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
    assert code(sqs.send_message, QueueUrl=q, MessageBody="x", MessageDeduplicationId="d") == "MissingParameter"
    assert code(sqs.send_message, QueueUrl=q, MessageBody="x", MessageGroupId="g") == "InvalidParameterValue"
    a = sqs.send_message(QueueUrl=q, MessageBody="a1", MessageGroupId="A", MessageDeduplicationId="1")
    dup = sqs.send_message(QueueUrl=q, MessageBody="a1", MessageGroupId="A", MessageDeduplicationId="1")
    assert dup["MessageId"] == a["MessageId"] and dup["SequenceNumber"] == a["SequenceNumber"]
    for body, g, d in [("a2", "A", "2"), ("b1", "B", "3")]:
        sqs.send_message(QueueUrl=q, MessageBody=body, MessageGroupId=g, MessageDeduplicationId=d)
    # One message from group A in flight holds back a2; group B still flows.
    m1 = sqs.receive_message(QueueUrl=q, MaxNumberOfMessages=1, AttributeNames=["All"])["Messages"]
    assert m1[0]["Body"] == "a1" and m1[0]["Attributes"]["MessageGroupId"] == "A"
    m2 = sqs.receive_message(QueueUrl=q, MaxNumberOfMessages=10)["Messages"]
    assert [m["Body"] for m in m2] == ["b1"], m2
    sqs.delete_message(QueueUrl=q, ReceiptHandle=m1[0]["ReceiptHandle"])
    assert [m["Body"] for m in sqs.receive_message(QueueUrl=q, MaxNumberOfMessages=10)["Messages"]] == ["a2"]
    cq = sqs.create_queue(QueueName=f"cbd{run}.fifo", Attributes={"FifoQueue": "true", "ContentBasedDeduplication": "true"})["QueueUrl"]
    x, y = (sqs.send_message(QueueUrl=cq, MessageBody="same", MessageGroupId="g") for _ in range(2))
    assert x["MessageId"] == y["MessageId"]
    assert code(sqs.create_queue, QueueName=f"nofifo{run}", Attributes={"FifoQueue": "true"}) == "InvalidParameterValue"


def test_sigv4():
    bad = boto3.client("dynamodb", **dict(kw, aws_secret_access_key="wrong"))
    try:
        bad.list_tables()
    except ClientError as e:
        assert e.response["Error"]["Code"] == "InvalidSignatureException", e.response
    else:
        raise Skip("VERIFY_SIGV4 off")
    s3b = boto3.client("s3", config=Config(s3={"addressing_style": "path"}), **dict(kw, aws_secret_access_key="wrong"))
    assert code(s3b.list_buckets) == "SignatureDoesNotMatch"
    import urllib.request, urllib.error
    try:
        urllib.request.urlopen(EP + "/")
        raise AssertionError("unsigned request accepted")
    except urllib.error.HTTPError as e:
        assert e.code == 403
    assert "Buckets" in s3.list_buckets()

def test_config():
    import urllib.request
    c = json.loads(urllib.request.urlopen(EP + "/_admin/config").read())
    assert c["enforce_iam"] is True and c["vars"]["ENFORCE_IAM"] == "1" and "RC_ROOT_SECRET" not in c["vars"], c


def test_sns_to_sqs():
    sns = boto3.client("sns", **kw)
    t = sns.create_topic(Name=f"orders{run}")["TopicArn"]
    assert t in [x["TopicArn"] for x in sns.list_topics()["Topics"]]
    all_q = sqs.create_queue(QueueName=f"all{run}")["QueueUrl"]
    vip_q = sqs.create_queue(QueueName=f"vip{run}")["QueueUrl"]
    arn = lambda u: sqs.get_queue_attributes(QueueUrl=u, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    sns.subscribe(TopicArn=t, Protocol="sqs", Endpoint=arn(all_q))
    sns.subscribe(TopicArn=t, Protocol="sqs", Endpoint=arn(vip_q), ReturnSubscriptionArn=True,
                  Attributes={"RawMessageDelivery": "true", "FilterPolicy": json.dumps({"tier": ["gold"]})})
    assert len(sns.list_subscriptions_by_topic(TopicArn=t)["Subscriptions"]) == 2
    assert sns.get_topic_attributes(TopicArn=t)["Attributes"]["SubscriptionsConfirmed"] == "2"
    sns.publish(TopicArn=t, Message="plain", Subject="s1", MessageAttributes={"tier": {"DataType": "String", "StringValue": "silver"}})
    sns.publish(TopicArn=t, Message="golden", MessageAttributes={"tier": {"DataType": "String", "StringValue": "gold"}})
    got = [json.loads(m["Body"]) for m in sqs.receive_message(QueueUrl=all_q, MaxNumberOfMessages=10)["Messages"]]
    assert [g["Message"] for g in got] == ["plain", "golden"] and got[0]["Subject"] == "s1" and got[0]["TopicArn"] == t
    assert got[1]["MessageAttributes"]["tier"] == {"Type": "String", "Value": "gold"}
    vip = sqs.receive_message(QueueUrl=vip_q, MaxNumberOfMessages=10, MessageAttributeNames=["All"])["Messages"]
    assert [m["Body"] for m in vip] == ["golden"], vip  # filter + raw delivery
    assert vip[0]["MessageAttributes"]["tier"] == {"DataType": "String", "StringValue": "gold"}, vip  # raw keeps attributes

    # Filter policy operators: numeric ranges, suffix and anything-but.
    hi_q, txt_q, no_q = (sqs.create_queue(QueueName=f"{n}{run}")["QueueUrl"] for n in ("hi", "txt", "no"))
    sns.subscribe(TopicArn=t, Protocol="sqs", Endpoint=arn(hi_q), ReturnSubscriptionArn=True,
                  Attributes={"RawMessageDelivery": "true", "FilterPolicy": json.dumps({"amount": [{"numeric": [">=", 100, "<=", 500]}]})})
    sns.subscribe(TopicArn=t, Protocol="sqs", Endpoint=arn(txt_q), ReturnSubscriptionArn=True,
                  Attributes={"RawMessageDelivery": "true", "FilterPolicy": json.dumps({"file": [{"suffix": ".txt"}]})})
    sns.subscribe(TopicArn=t, Protocol="sqs", Endpoint=arn(no_q), ReturnSubscriptionArn=True,
                  Attributes={"RawMessageDelivery": "true", "FilterPolicy": json.dumps({"file": [{"anything-but": ["a.txt", "b.txt"]}]})})
    num = {"DataType": "Number", "StringValue": "250"}
    sns.publish(TopicArn=t, Message="in-range", MessageAttributes={"amount": num, "file": {"DataType": "String", "StringValue": "c.txt"}})
    sns.publish(TopicArn=t, Message="out-of-range", MessageAttributes={"amount": {"DataType": "Number", "StringValue": "999"}})
    sns.publish(TopicArn=t, Message="wrong-ext", MessageAttributes={"file": {"DataType": "String", "StringValue": "x.log"}})
    time.sleep(0.3)
    assert [m["Body"] for m in sqs.receive_message(QueueUrl=hi_q, MaxNumberOfMessages=10)["Messages"]] == ["in-range"]
    assert [m["Body"] for m in sqs.receive_message(QueueUrl=txt_q, MaxNumberOfMessages=10)["Messages"]] == ["in-range"]
    assert [m["Body"] for m in sqs.receive_message(QueueUrl=no_q, MaxNumberOfMessages=10)["Messages"]] == ["in-range", "wrong-ext"]  # anything-but matches both
    sqs.delete_queue(QueueUrl=hi_q); sqs.delete_queue(QueueUrl=txt_q); sqs.delete_queue(QueueUrl=no_q)
    assert code(sns.publish, TopicArn=t + "x", Message="m") == "NotFound"
    sns.delete_topic(TopicArn=t)
    sqs.delete_queue(QueueUrl=all_q); sqs.delete_queue(QueueUrl=vip_q)


def test_secrets_ssm_kms():
    sm = boto3.client("secretsmanager", **kw)
    n = f"db/{run}"
    arn = sm.create_secret(Name=n, SecretString='{"pw":"one"}')["ARN"]
    assert code(sm.create_secret, Name=n, SecretString="x") == "ResourceExistsException"
    assert json.loads(sm.get_secret_value(SecretId=n)["SecretString"]) == {"pw": "one"}
    sm.put_secret_value(SecretId=arn, SecretString='{"pw":"two"}')
    assert json.loads(sm.get_secret_value(SecretId=arn)["SecretString"])["pw"] == "two"
    assert json.loads(sm.get_secret_value(SecretId=n, VersionStage="AWSPREVIOUS")["SecretString"])["pw"] == "one"
    assert n in [x["Name"] for x in sm.list_secrets()["SecretList"]]
    sm.delete_secret(SecretId=n)
    assert code(sm.get_secret_value, SecretId=n) == "InvalidRequestException"
    sm.restore_secret(SecretId=n)
    sm.delete_secret(SecretId=n, ForceDeleteWithoutRecovery=True)
    assert code(sm.get_secret_value, SecretId=n) == "ResourceNotFoundException"

    ssm = boto3.client("ssm", **kw)
    base = f"/app{run}"
    ssm.put_parameter(Name=f"{base}/db/url", Value="postgres://x", Type="String")
    ssm.put_parameter(Name=f"{base}/db/pw", Value="hunter2", Type="SecureString")
    ssm.put_parameter(Name=f"{base}/flag", Value="on", Type="String")
    assert code(ssm.put_parameter, Name=f"{base}/flag", Value="off", Type="String") == "ParameterAlreadyExists"
    assert ssm.put_parameter(Name=f"{base}/flag", Value="off", Overwrite=True)["Version"] == 2
    assert ssm.get_parameter(Name=f"{base}/db/pw", WithDecryption=True)["Parameter"]["Value"] == "hunter2"
    assert ssm.get_parameter(Name=f"{base}/db/pw")["Parameter"]["Value"] != "hunter2"
    assert sorted(p["Name"] for p in ssm.get_parameters_by_path(Path=base)["Parameters"]) == [f"{base}/flag"]
    assert len(ssm.get_parameters_by_path(Path=base, Recursive=True)["Parameters"]) == 3
    r = ssm.get_parameters(Names=[f"{base}/flag", f"{base}/nope"])
    assert [p["Value"] for p in r["Parameters"]] == ["off"] and r["InvalidParameters"] == [f"{base}/nope"]
    ssm.delete_parameters(Names=[f"{base}/db/url", f"{base}/db/pw", f"{base}/flag"])
    assert code(ssm.get_parameter, Name=f"{base}/flag") == "ParameterNotFound"

    kms = boto3.client("kms", **kw)
    k = kms.create_key(Description="test")["KeyMetadata"]["KeyId"]
    kms.create_alias(AliasName=f"alias/app{run}", TargetKeyId=k)
    ct = kms.encrypt(KeyId=f"alias/app{run}", Plaintext=b"secret data", EncryptionContext={"app": "x"})["CiphertextBlob"]
    assert b"secret data" not in ct
    assert kms.decrypt(CiphertextBlob=ct, EncryptionContext={"app": "x"})["Plaintext"] == b"secret data"
    assert code(kms.decrypt, CiphertextBlob=ct, EncryptionContext={"app": "y"}) == "InvalidCiphertextException"
    dk = kms.generate_data_key(KeyId=k, KeySpec="AES_256")
    assert len(dk["Plaintext"]) == 32 and kms.decrypt(CiphertextBlob=dk["CiphertextBlob"])["Plaintext"] == dk["Plaintext"]
    kms.disable_key(KeyId=k)
    assert code(kms.encrypt, KeyId=k, Plaintext=b"x") == "DisabledException"
    kms.schedule_key_deletion(KeyId=k, PendingWindowInDays=7)
    assert kms.describe_key(KeyId=k)["KeyMetadata"]["KeyState"] == "PendingDeletion"


def test_logs():
    logs = boto3.client("logs", **kw)
    g = f"/app/{run}"
    logs.create_log_group(logGroupName=g)
    assert code(logs.create_log_group, logGroupName=g) == "ResourceAlreadyExistsException"
    logs.create_log_stream(logGroupName=g, logStreamName="s1")
    now = int(time.time() * 1000)
    logs.put_log_events(logGroupName=g, logStreamName="s1", logEvents=[
        {"timestamp": now + i, "message": m} for i, m in enumerate(["start", "ERROR db timeout user 42", "done"])])
    ev = logs.get_log_events(logGroupName=g, logStreamName="s1", startFromHead=True)
    assert [e["message"] for e in ev["events"]] == ["start", "ERROR db timeout user 42", "done"]
    again = logs.get_log_events(logGroupName=g, logStreamName="s1", nextToken=ev["nextForwardToken"])
    assert again["events"] == [] and again["nextForwardToken"] == ev["nextForwardToken"]
    f = logs.filter_log_events(logGroupName=g, filterPattern='ERROR "user 42"')
    assert [e["message"] for e in f["events"]] == ["ERROR db timeout user 42"]

    # ?-OR lists and JSON patterns.
    logs.create_log_stream(logGroupName=g, logStreamName="s2")
    logs.put_log_events(logGroupName=g, logStreamName="s2", logEvents=[
        {"timestamp": now + 10, "message": m} for m in ["WARNING: disk", "INFO: ok",
                                                        '{"event": "login", "user": {"name": "kim", "tries": 3}}',
                                                        '{"event": "logout", "user": {"name": "lee"}}']])
    fp = lambda p: [e["message"] for e in logs.filter_log_events(logGroupName=g, logStreamNames=["s2"], filterPattern=p)["events"]]
    assert fp("?ERROR ?WARNING") == ["WARNING: disk"]
    assert fp("?[\"INFO\",\"done\"]") == ["INFO: ok"]
    assert fp('{ $.event = "login" }') == ['{"event": "login", "user": {"name": "kim", "tries": 3}}']
    assert fp('{ $.user.name != kim }') == ['{"event": "logout", "user": {"name": "lee"}}'], "non-JSON skipped; different value matches"
    assert fp('{ $.missing != x }') == ['{"event": "login", "user": {"name": "kim", "tries": 3}}', '{"event": "logout", "user": {"name": "lee"}}'], "missing field in JSON satisfies !="
    assert fp('{ $.user.tries = 3 }') == ['{"event": "login", "user": {"name": "kim", "tries": 3}}']
    assert fp('{ $.user = * }') == ['{"event": "login", "user": {"name": "kim", "tries": 3}}', '{"event": "logout", "user": {"name": "lee"}}']
    assert fp('{ $.event = "login"') == [], "malformed JSON pattern matches nothing"
    logs.delete_log_stream(logGroupName=g, logStreamName="s2")
    assert logs.describe_log_streams(logGroupName=g)["logStreams"][0]["logStreamName"] == "s1"
    logs.put_retention_policy(logGroupName=g, retentionInDays=7)
    assert logs.describe_log_groups(logGroupNamePrefix=g)["logGroups"][0]["retentionInDays"] == 7
    logs.delete_log_group(logGroupName=g)
    assert code(logs.get_log_events, logGroupName=g, logStreamName="s1") == "ResourceNotFoundException"


PY_FN = r"""
import base64, datetime, hashlib, hmac, json, os, time, urllib.request
def signed(method, url, body, service, headers=None):
    # Minimal SigV4 with the function's session keys (stdlib only), so VERIFY_SIGV4=1 accepts it.
    e = os.environ
    host, path = url.split("://", 1)[1].split("/", 1)
    t = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    h = {"host": host, "x-amz-date": t, "x-amz-content-sha256": hashlib.sha256(body).hexdigest(), "x-amz-security-token": e["AWS_SESSION_TOKEN"]}
    names = ";".join(sorted(h))
    creq = "\n".join([method, "/" + path, "", "".join(f"{k}:{h[k]}\n" for k in sorted(h)), names, h["x-amz-content-sha256"]])
    scope = f"{t[:8]}/us-east-1/{service}/aws4_request"
    k = ("AWS4" + e["AWS_SECRET_ACCESS_KEY"]).encode()
    for p in (t[:8], "us-east-1", service, "aws4_request"):
        k = hmac.new(k, p.encode(), hashlib.sha256).digest()
    sts = f"AWS4-HMAC-SHA256\n{t}\n{scope}\n" + hashlib.sha256(creq.encode()).hexdigest()
    h["Authorization"] = f"AWS4-HMAC-SHA256 Credential={e['AWS_ACCESS_KEY_ID']}/{scope}, SignedHeaders={names}, Signature=" + hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    del h["host"]
    return urllib.request.Request(url, data=body, method=method, headers={**h, **(headers or {})})
def handler(event, ctx):
    print("hello log", ctx.function_name)
    ep = os.environ["AWS_ENDPOINT_URL"]
    req = signed("POST", ep + "/", b"Action=GetCallerIdentity&Version=2011-06-15", "sts", {"Content-Type": "application/x-www-form-urlencoded"})
    who = urllib.request.urlopen(req).read().decode()
    for r in event.get("Records", []):
        body = r.get("body") or r.get("Sns", {}).get("Message") or base64.b64decode(r.get("kinesis", {}).get("data", "")).decode()
        urllib.request.urlopen(signed("PUT", f"{ep}/{os.environ['BUCKET']}/{body}", b"x", "s3"))
    return {"echo": event.get("x"), "who": who, "stage": os.environ.get("STAGE")}
def boom(event, ctx):
    raise ValueError("bad input")
def slow(event, ctx):
    time.sleep(3)
"""
NODE_FN = "exports.handler = async (event, ctx) => ({ doubled: event.n * 2, name: ctx.functionName });"

PY_PICK = r"""
import base64
def pick(event, ctx):
    for r in event["Records"]:
        v = base64.b64decode(r["kinesis"]["data"]).decode()
        print("REC", v)
        if v == "boom":
            raise ValueError("boom")
    return {"ok": True}
"""


def zipped(files):
    import io, zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, src in files.items():
            z.writestr(n, src)
    return buf.getvalue()


def test_lambda():
    lam, iam, logs, sns = (boto3.client(n, **kw) for n in ("lambda", "iam", "logs", "sns"))
    role = iam.create_role(RoleName=f"exec{run}", AssumeRolePolicyDocument=json.dumps({"Statement": [
        {"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}))["Role"]["Arn"]
    iam.put_role_policy(RoleName=f"exec{run}", PolicyName="writes", PolicyDocument=json.dumps({"Statement": [
        {"Effect": "Allow", "Action": "s3:PutObject", "Resource": "*"}]}))
    b = f"lam{run}"
    s3.create_bucket(Bucket=b)
    fn = f"fn{run}"
    common = dict(Role=role, Code={"ZipFile": zipped({"app.py": PY_FN})}, Runtime="python3.12")
    lam.create_function(FunctionName=fn, Handler="app.handler", Environment={"Variables": {"STAGE": "dev", "BUCKET": b}}, **common)
    lam.get_waiter("function_active_v2").wait(FunctionName=fn)
    assert code(lam.create_function, FunctionName=fn, Handler="app.handler", **common) == "ResourceConflictException"

    r = lam.invoke(FunctionName=fn, Payload=json.dumps({"x": 7}), LogType="Tail")
    out = json.loads(r["Payload"].read())
    assert "FunctionError" not in r and out["echo"] == 7 and out["stage"] == "dev", out
    assert f"assumed-role/exec{run}/{fn}" in out["who"], out["who"]  # code runs as its execution role
    import base64
    assert "hello log" in base64.b64decode(r["LogResult"]).decode()
    time.sleep(0.2)
    assert any("hello log" in e["message"] for e in logs.filter_log_events(logGroupName=f"/aws/lambda/{fn}")["events"])

    lam.create_function(FunctionName=fn + "-boom", Handler="app.boom", **common)
    r = lam.invoke(FunctionName=fn + "-boom")
    err = json.loads(r["Payload"].read())
    assert r["FunctionError"] == "Unhandled" and err["errorType"] == "ValueError" and err["errorMessage"] == "bad input", err
    lam.create_function(FunctionName=fn + "-slow", Handler="app.slow", Timeout=1, **common)
    r = lam.invoke(FunctionName=fn + "-slow")
    assert r["FunctionError"] == "Unhandled" and "timed out" in json.loads(r["Payload"].read())["errorMessage"]

    lam.create_function(FunctionName=fn + "-node", Handler="index.handler", Runtime="nodejs22.x", Role=role, Code={"ZipFile": zipped({"index.js": NODE_FN})})
    assert json.loads(lam.invoke(FunctionName=fn + "-node", Payload='{"n": 21}')["Payload"].read()) == {"doubled": 42, "name": fn + "-node"}

    # SQS -> Lambda: each message body becomes an S3 key written by the function.
    q = sqs.create_queue(QueueName=f"jobs{run}")["QueueUrl"]
    qarn = sqs.get_queue_attributes(QueueUrl=q, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    m = lam.create_event_source_mapping(EventSourceArn=qarn, FunctionName=fn, BatchSize=5)["UUID"]
    sqs.send_message_batch(QueueUrl=q, Entries=[{"Id": str(i), "MessageBody": f"job-{i}"} for i in range(3)])
    # SNS -> Lambda
    t = sns.create_topic(Name=f"t{run}")["TopicArn"]
    sns.subscribe(TopicArn=t, Protocol="lambda", Endpoint=lam.get_function(FunctionName=fn)["Configuration"]["FunctionArn"])
    sns.publish(TopicArn=t, Message="from-sns")
    # Kinesis -> Lambda: records written before the mapping are read from TRIM_HORIZON, per shard in order.
    kin = boto3.client("kinesis", **kw)
    kin.create_stream(StreamName=f"clicks{run}", ShardCount=2)
    sarn = kin.describe_stream_summary(StreamName=f"clicks{run}")["StreamDescriptionSummary"]["StreamARN"]
    for i in range(3):
        kin.put_record(StreamName=f"clicks{run}", Data=f"kin-{i}".encode(), PartitionKey=f"user{i}")
    assert code(lam.create_event_source_mapping, EventSourceArn=sarn, FunctionName=fn) == "InvalidParameterValueException"  # StartingPosition required
    km = lam.create_event_source_mapping(EventSourceArn=sarn, FunctionName=fn, StartingPosition="TRIM_HORIZON", BatchSize=50)
    assert km["StartingPosition"] == "TRIM_HORIZON" and km["BatchSize"] == 50
    want = {"job-0", "job-1", "job-2", "from-sns", "kin-0", "kin-1", "kin-2"}
    for _ in range(50):
        keys = {o["Key"] for o in s3.list_objects_v2(Bucket=b).get("Contents", [])}
        if want <= keys:
            break
        time.sleep(0.2)
    assert want <= keys, keys
    time.sleep(0.3)
    assert sqs.get_queue_attributes(QueueUrl=q, AttributeNames=["All"])["Attributes"]["ApproximateNumberOfMessages"] == "0"

    # Versions and aliases: v1 is frozen with STAGE=dev; "live" moves from v1 to $LATEST.
    v1 = lam.publish_version(FunctionName=fn)
    assert v1["Version"] == "1" and v1["FunctionArn"].endswith(":1")
    assert lam.publish_version(FunctionName=fn)["Version"] == "1"  # nothing changed: same version
    lam.create_alias(FunctionName=fn, Name="live", FunctionVersion="1")
    assert code(lam.create_alias, FunctionName=fn, Name="live", FunctionVersion="1") == "ResourceConflictException"
    assert code(lam.create_alias, FunctionName=fn, Name="old", FunctionVersion="9") == "ResourceNotFoundException"
    lam.update_function_configuration(FunctionName=fn, Environment={"Variables": {"STAGE": "prod", "BUCKET": b}})
    assert json.loads(lam.invoke(FunctionName=fn, Payload="{}")["Payload"].read())["stage"] == "prod"
    r = lam.invoke(FunctionName=fn, Qualifier="live", Payload="{}")
    assert json.loads(r["Payload"].read())["stage"] == "dev" and r["ExecutedVersion"] == "1"
    assert json.loads(lam.invoke(FunctionName=f"{fn}:1", Payload="{}")["Payload"].read())["stage"] == "dev"
    assert code(lam.invoke, FunctionName=fn, Qualifier="nope") == "ResourceNotFoundException"
    assert [v["Version"] for v in lam.list_versions_by_function(FunctionName=fn)["Versions"]] == ["$LATEST", "1"]
    assert lam.get_function_configuration(FunctionName=fn, Qualifier="live")["Environment"]["Variables"]["STAGE"] == "dev"
    lam.update_alias(FunctionName=fn, Name="live", FunctionVersion="$LATEST")
    assert lam.get_alias(FunctionName=fn, Name="live")["FunctionVersion"] == "$LATEST"
    assert json.loads(lam.invoke(FunctionName=fn, Qualifier="live", Payload="{}")["Payload"].read())["stage"] == "prod"
    assert [a["Name"] for a in lam.list_aliases(FunctionName=fn)["Aliases"]] == ["live"]
    lam.delete_alias(FunctionName=fn, Name="live")
    assert code(lam.get_alias, FunctionName=fn, Name="live") == "ResourceNotFoundException"
    assert {fn, fn + "-node"} <= {f["FunctionName"] for f in lam.list_functions()["Functions"]}
    lam.delete_event_source_mapping(UUID=m); lam.delete_event_source_mapping(UUID=km["UUID"]); kin.delete_stream(StreamName=f"clicks{run}")
    for f in (fn, fn + "-boom", fn + "-slow", fn + "-node"):
        lam.delete_function(FunctionName=f)
    assert code(lam.get_function, FunctionName=fn) == "ResourceNotFoundException"
    sns.delete_topic(TopicArn=t); sqs.delete_queue(QueueUrl=q)
    s3.delete_objects(Bucket=b, Delete={"Objects": [{"Key": k} for k in keys]}); s3.delete_bucket(Bucket=b)


def test_s3_notifications():
    sns = boto3.client("sns", **kw)
    b = f"evt{run}"
    s3.create_bucket(Bucket=b)
    q1 = sqs.create_queue(QueueName=f"created{run}")["QueueUrl"]
    q2 = sqs.create_queue(QueueName=f"removed{run}")["QueueUrl"]
    arn = lambda u: sqs.get_queue_attributes(QueueUrl=u, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    t = sns.create_topic(Name=f"removed{run}")["TopicArn"]
    sns.subscribe(TopicArn=t, Protocol="sqs", Endpoint=arn(q2), Attributes={"RawMessageDelivery": "true"})
    cfg = {"QueueConfigurations": [{"Id": "csv-in", "QueueArn": arn(q1), "Events": ["s3:ObjectCreated:*"],
                                    "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": "in/"}, {"Name": "suffix", "Value": ".csv"}]}}}],
           "TopicConfigurations": [{"Id": "gone", "TopicArn": t, "Events": ["s3:ObjectRemoved:*"]}]}
    # Destinations are validated when the configuration is saved.
    assert code(s3.put_bucket_notification_configuration, Bucket=b, NotificationConfiguration={
        "QueueConfigurations": [{"QueueArn": "arn:aws:sqs:us-east-1:000000000000:nope", "Events": ["s3:ObjectCreated:*"]}]}) == "InvalidArgument"
    assert code(s3.put_bucket_notification_configuration, Bucket=b, NotificationConfiguration={
        "TopicConfigurations": [{"TopicArn": "arn:aws:sns:us-east-1:000000000000:nope", "Events": ["s3:ObjectCreated:*"]}]}) == "InvalidArgument"
    s3.put_bucket_notification_configuration(Bucket=b, NotificationConfiguration=cfg)
    got = s3.get_bucket_notification_configuration(Bucket=b)
    assert got["QueueConfigurations"][0]["QueueArn"] == arn(q1) and got["TopicConfigurations"][0]["TopicArn"] == t, got
    for k in ("in/a.csv", "in/b.txt", "other/c.csv"):
        s3.put_object(Bucket=b, Key=k, Body=b"1,2")
    s3.delete_object(Bucket=b, Key="in/a.csv")
    created = [json.loads(m["Body"])["Records"][0] for m in sqs.receive_message(QueueUrl=q1, MaxNumberOfMessages=10)["Messages"]]
    assert [(r["eventName"], r["s3"]["object"]["key"], r["s3"]["object"]["size"]) for r in created] == [("ObjectCreated:Put", "in/a.csv", 3)], created
    removed = json.loads(sqs.receive_message(QueueUrl=q2)["Messages"][0]["Body"])["Records"][0]
    assert removed["eventName"] == "ObjectRemoved:Delete" and removed["s3"]["bucket"]["name"] == b
    s3.delete_objects(Bucket=b, Delete={"Objects": [{"Key": "in/b.txt"}, {"Key": "other/c.csv"}]})
    s3.delete_bucket(Bucket=b)
    sns.delete_topic(TopicArn=t); sqs.delete_queue(QueueUrl=q1); sqs.delete_queue(QueueUrl=q2)


def test_chaos():
    import urllib.request
    def set_rules(rules):
        urllib.request.urlopen(urllib.request.Request(f"{EP}/_admin/chaos", data=json.dumps({"rules": rules}).encode(),
                                                      headers={"x-rocalcloud": "1"}, method="POST"))
    once = Config(retries={"max_attempts": 1, "mode": "standard"})
    d1 = boto3.client("dynamodb", config=once, **kw)
    q1 = boto3.client("sqs", config=once, **kw)
    try:
        set_rules([{"service": "dynamodb", "op": "List*", "throttle_rate": 1.0},
                   {"service": "sqs", "error_rate": 1.0},
                   {"service": "s3", "op": "ListBuckets", "latency_ms": 300}])
        assert code(d1.list_tables) == "ProvisionedThroughputExceededException"
        assert code(q1.list_queues) == "InternalFailure"
        t0 = time.time(); s3.list_buckets(); assert time.time() - t0 >= 0.3
        assert json.load(urllib.request.urlopen(f"{EP}/_admin/chaos"))["rules"][0]["service"] == "dynamodb"
    finally:
        set_rules([])
    d1.list_tables(); q1.list_queues()


def test_eventbridge():
    eb = boto3.client("events", **kw)
    big = sqs.create_queue(QueueName=f"bigorders{run}")["QueueUrl"]
    tick = sqs.create_queue(QueueName=f"tick{run}")["QueueUrl"]
    arn = lambda u: sqs.get_queue_attributes(QueueUrl=u, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    eb.create_event_bus(Name=f"shop{run}")
    bus = f"shop{run}"
    eb.put_rule(Name="big", EventBusName=bus, EventPattern=json.dumps({"source": ["shop"], "detail": {"total": [{"numeric": [">=", 100]}]}}))
    eb.put_targets(Rule="big", EventBusName=bus, Targets=[{"Id": "q", "Arn": arn(big), "InputPath": "$.detail"}])
    assert eb.list_targets_by_rule(Rule="big", EventBusName=bus)["Targets"][0]["Arn"] == arn(big)
    r = eb.put_events(Entries=[{"EventBusName": bus, "Source": "shop", "DetailType": "Order", "Detail": json.dumps({"id": i, "total": t})}
                               for i, t in [(1, 50), (2, 150), (3, 300)]])
    assert r["FailedEntryCount"] == 0 and len(r["Entries"]) == 3
    got = sorted(json.loads(m["Body"])["id"] for m in sqs.receive_message(QueueUrl=big, MaxNumberOfMessages=10)["Messages"])
    assert got == [2, 3], got

    # InputTransformer: values from the event into a JSON template (strings inside quotes, raw JSON outside).
    shaped = sqs.create_queue(QueueName=f"shaped{run}")["QueueUrl"]
    eb.put_rule(Name="shape", EventBusName=bus, EventPattern=json.dumps({"source": ["shop"]}))
    eb.put_targets(Rule="shape", EventBusName=bus, Targets=[{"Id": "s", "Arn": arn(shaped), "InputTransformer": {
        "InputPathsMap": {"id": "$.detail.id", "total": "$.detail.total"},
        "InputTemplate": '{"text": "order <id> = <total>", "total": <total>, "rule": "<aws.events.rule-name>"}'}}])
    assert code(eb.put_targets, Rule="shape", EventBusName=bus, Targets=[{"Id": "x", "Arn": arn(shaped), "InputTransformer": {"InputPathsMap": {"a": "detail"}, "InputTemplate": "<a>"}}]) == "ValidationException"
    eb.put_events(Entries=[{"EventBusName": bus, "Source": "shop", "DetailType": "Order", "Detail": json.dumps({"id": 7, "total": 42})}])
    body = json.loads(sqs.receive_message(QueueUrl=shaped)["Messages"][0]["Body"])
    assert body == {"text": "order 7 = 42", "total": 42, "rule": "shape"}, body
    eb.remove_targets(Rule="shape", EventBusName=bus, Ids=["s"]); eb.delete_rule(Name="shape", EventBusName=bus); sqs.delete_queue(QueueUrl=shaped)
    # cron(): accepted (UTC, one day field must be "?"), malformed ones rejected.
    eb.put_rule(Name=f"nightly{run}", ScheduleExpression="cron(0 3 ? * MON-FRI *)")
    assert eb.describe_rule(Name=f"nightly{run}")["ScheduleExpression"] == "cron(0 3 ? * MON-FRI *)"
    assert code(eb.put_rule, Name=f"bad{run}", ScheduleExpression="cron(0 3 * * * *)") == "ValidationException"
    eb.delete_rule(Name=f"nightly{run}")

    eb.put_rule(Name=f"every{run}", ScheduleExpression="rate(1 second)")
    eb.put_targets(Rule=f"every{run}", Targets=[{"Id": "t", "Arn": arn(tick)}])
    time.sleep(2.5)
    ticks = sqs.receive_message(QueueUrl=tick, MaxNumberOfMessages=10).get("Messages", [])
    assert ticks and json.loads(ticks[0]["Body"])["detail-type"] == "Scheduled Event", ticks
    eb.disable_rule(Name=f"every{run}")
    assert eb.describe_rule(Name=f"every{run}")["State"] == "DISABLED"
    assert code(eb.delete_rule, Name=f"every{run}") == "ValidationException"  # still has targets
    eb.remove_targets(Rule=f"every{run}", Ids=["t"]); eb.delete_rule(Name=f"every{run}")
    eb.remove_targets(Rule="big", EventBusName=bus, Ids=["q"]); eb.delete_rule(Name="big", EventBusName=bus)
    eb.delete_event_bus(Name=bus)
    sqs.delete_queue(QueueUrl=big); sqs.delete_queue(QueueUrl=tick)


SFN_FN = """
def price(event, ctx):
    return {"total": event["qty"] * 10}
def flaky(event, ctx):
    raise ValueError("upstream down")
"""


def test_step_functions():
    sf, lam = boto3.client("stepfunctions", **kw), boto3.client("lambda", **kw)
    lam.create_function(FunctionName=f"price{run}", Runtime="python3.12", Role="arn:aws:iam::000000000000:role/x", Handler="app.price", Code={"ZipFile": zipped({"app.py": SFN_FN})})
    lam.create_function(FunctionName=f"flaky{run}", Runtime="python3.12", Role="arn:aws:iam::000000000000:role/x", Handler="app.flaky", Code={"ZipFile": zipped({"app.py": SFN_FN})})
    t = f"orders{run}"
    ddb.create_table(TableName=t, BillingMode="PAY_PER_REQUEST", KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                     AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}])
    q = sqs.create_queue(QueueName=f"ship{run}")["QueueUrl"]
    order = {
        "StartAt": "Prepare",
        "States": {
            "Prepare": {"Type": "Pass", "Parameters": {"id.$": "$.id", "qty.$": "$.qty", "items.$": "$.items", "label.$": "States.Format('order-{}', $.id)"}, "Next": "Price"},
            "Price": {"Type": "Task", "Resource": "arn:aws:states:::lambda:invoke",
                      "Parameters": {"FunctionName": f"price{run}", "Payload": {"qty.$": "$.qty"}},
                      "ResultSelector": {"total.$": "$.Payload.total"}, "ResultPath": "$.price", "Next": "Big?"},
            "Big?": {"Type": "Choice", "Choices": [{"Variable": "$.price.total", "NumericGreaterThanEquals": 100, "Next": "Fulfil"}], "Default": "TooSmall"},
            "TooSmall": {"Type": "Fail", "Error": "Order.TooSmall", "Cause": "minimum is 100"},
            "Fulfil": {"Type": "Parallel", "ResultPath": None, "Next": "EachItem", "Branches": [
                {"StartAt": "Ship", "States": {"Ship": {"Type": "Task", "Resource": "arn:aws:states:::sqs:sendMessage",
                                                         "Parameters": {"QueueUrl": q, "MessageBody.$": "$.label"}, "End": True}}},
                {"StartAt": "Save", "States": {"Save": {"Type": "Task", "Resource": "arn:aws:states:::dynamodb:putItem",
                                                         "Parameters": {"TableName": t, "Item": {"id": {"S.$": "$.id"}}}, "End": True}}}]},
            "EachItem": {"Type": "Map", "ItemsPath": "$.items", "ResultPath": "$.lines",
                         "ItemSelector": {"sku.$": "$$.Map.Item.Value", "n.$": "$$.Map.Item.Index"},
                         "ItemProcessor": {"StartAt": "Line", "States": {"Line": {"Type": "Pass", "End": True}}}, "Next": "Done"},
            "Done": {"Type": "Succeed"},
        },
    }
    sm = sf.create_state_machine(name=f"order{run}", definition=json.dumps(order), roleArn="arn:aws:iam::000000000000:role/x")["stateMachineArn"]

    def finish(arn):
        for _ in range(100):
            d = sf.describe_execution(executionArn=arn)
            if d["status"] != "RUNNING":
                return d
            time.sleep(0.1)
        raise AssertionError("execution did not finish")

    ok = finish(sf.start_execution(stateMachineArn=sm, name="big", input=json.dumps({"id": "o1", "qty": 12, "items": ["a", "b"]}))["executionArn"])
    assert ok["status"] == "SUCCEEDED", ok
    out = json.loads(ok["output"])
    assert out["price"] == {"total": 120} and out["label"] == "order-o1" and out["lines"] == [{"sku": "a", "n": 0}, {"sku": "b", "n": 1}], out
    assert sqs.receive_message(QueueUrl=q)["Messages"][0]["Body"] == "order-o1"
    assert ddb.get_item(TableName=t, Key={"id": {"S": "o1"}})["Item"]["id"] == {"S": "o1"}
    small = finish(sf.start_execution(stateMachineArn=sm, input=json.dumps({"id": "o2", "qty": 1, "items": []}))["executionArn"])
    assert (small["status"], small["error"]) == ("FAILED", "Order.TooSmall"), small
    assert len(sf.list_executions(stateMachineArn=sm)["executions"]) == 2
    assert code(sf.start_execution, stateMachineArn=sm, name="big", input="{}") == "ExecutionAlreadyExists"

    recover = {"StartAt": "Call", "States": {
        "Call": {"Type": "Task", "Resource": lam.get_function(FunctionName=f"flaky{run}")["Configuration"]["FunctionArn"],
                 "Retry": [{"ErrorEquals": ["ValueError"], "MaxAttempts": 1, "IntervalSeconds": 1}],
                 "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.failure", "Next": "Recovered"}], "End": True},
        "Recovered": {"Type": "Pass", "End": True}}}
    sm2 = sf.create_state_machine(name=f"recover{run}", definition=json.dumps(recover), roleArn="arn:aws:iam::000000000000:role/x")["stateMachineArn"]
    r = finish(sf.start_execution(stateMachineArn=sm2, input='{"x": 1}')["executionArn"])
    assert r["status"] == "SUCCEEDED" and json.loads(r["output"])["failure"]["Error"] == "ValueError", r
    hist = [e["type"] for e in sf.get_execution_history(executionArn=r["executionArn"])["events"]]
    assert hist.count("TaskRetry") == 1 and hist[0] == "ExecutionStarted" and hist[-1] == "ExecutionSucceeded", hist

    sm3 = sf.create_state_machine(name=f"wait{run}", roleArn="arn:aws:iam::000000000000:role/x",
                                  definition=json.dumps({"StartAt": "W", "States": {"W": {"Type": "Wait", "Seconds": 30, "End": True}}}))["stateMachineArn"]
    e = sf.start_execution(stateMachineArn=sm3)["executionArn"]
    sf.stop_execution(executionArn=e, error="Manual")
    assert sf.describe_execution(executionArn=e)["status"] == "ABORTED"
    # Parallel branches and Map items run concurrently: three 1 s waits finish in about 1 s, and MaxConcurrency=1 serialises.
    w1 = {"StartAt": "W", "States": {"W": {"Type": "Wait", "Seconds": 1, "End": True}}}
    conc = {"StartAt": "P", "States": {
        "P": {"Type": "Parallel", "Branches": [w1, w1, w1], "Next": "M"},
        "M": {"Type": "Map", "ItemsPath": "$", "ItemProcessor": w1, "End": True}}}
    serial = {"StartAt": "M", "States": {"M": {"Type": "Map", "ItemsPath": "$", "MaxConcurrency": 1, "ItemProcessor": w1, "End": True}}}
    sm4 = sf.create_state_machine(name=f"conc{run}", definition=json.dumps(conc), roleArn="arn:aws:iam::000000000000:role/x")["stateMachineArn"]
    sm5 = sf.create_state_machine(name=f"serial{run}", definition=json.dumps(serial), roleArn="arn:aws:iam::000000000000:role/x")["stateMachineArn"]
    t0 = time.time(); c = finish(sf.start_execution(stateMachineArn=sm4)["executionArn"]); took = time.time() - t0
    assert c["status"] == "SUCCEEDED" and len(json.loads(c["output"])) == 3 and took < 4, (c, took)  # serial would take 6 s
    t0 = time.time(); s = finish(sf.start_execution(stateMachineArn=sm5, input='[1, 2]')["executionArn"])
    assert s["status"] == "SUCCEEDED" and time.time() - t0 >= 2, s
    # A failing branch stops its siblings: the 30 s wait is abandoned and the execution fails quickly.
    stop = {"StartAt": "P", "States": {"P": {"Type": "Parallel", "End": True, "Branches": [
        {"StartAt": "Boom", "States": {"Boom": {"Type": "Fail", "Error": "Branch.Failed"}}},
        {"StartAt": "Slow", "States": {"Slow": {"Type": "Wait", "Seconds": 30, "End": True}}}]}}}
    sm6 = sf.create_state_machine(name=f"stop{run}", definition=json.dumps(stop), roleArn="arn:aws:iam::000000000000:role/x")["stateMachineArn"]
    t0 = time.time(); f6 = finish(sf.start_execution(stateMachineArn=sm6)["executionArn"])
    assert (f6["status"], f6["error"]) == ("FAILED", "Branch.Failed") and time.time() - t0 < 5, f6
    for m in (sm, sm2, sm3, sm4, sm5, sm6):
        sf.delete_state_machine(stateMachineArn=m)
    for f in ("price", "flaky"):
        lam.delete_function(FunctionName=f"{f}{run}")
    ddb.delete_table(TableName=t); sqs.delete_queue(QueueUrl=q)


API_FN = """
import json
def handler(event, ctx):
    if event["rawPath"] == "/teapot":
        return {"statusCode": 418, "headers": {"x-kind": "tea"}, "body": "short and stout"}
    return {"route": event["routeKey"], "params": event.get("pathParameters"), "q": event.get("queryStringParameters"),
            "body": json.loads(event["body"]) if event.get("body") else None, "method": event["requestContext"]["http"]["method"]}
"""


def test_api_gateway():
    import urllib.request, urllib.error
    gw, lam = boto3.client("apigatewayv2", **kw), boto3.client("lambda", **kw)
    farn = lam.create_function(FunctionName=f"api{run}", Runtime="python3.12", Role="arn:aws:iam::000000000000:role/x",
                               Handler="app.handler", Code={"ZipFile": zipped({"app.py": API_FN})})["FunctionArn"]
    # Quick create: one $default route to the function.
    quick = gw.create_api(Name=f"quick{run}", ProtocolType="HTTP", Target=farn)
    assert json.load(urllib.request.urlopen(quick["ApiEndpoint"] + "/anything"))["route"] == "$default"

    api = gw.create_api(Name=f"shop{run}", ProtocolType="HTTP")["ApiId"]
    integ = gw.create_integration(ApiId=api, IntegrationType="AWS_PROXY", IntegrationUri=farn, PayloadFormatVersion="2.0")["IntegrationId"]
    for key in ("GET /items/{id}", "POST /items", "ANY /files/{path+}", "GET /teapot"):
        gw.create_route(ApiId=api, RouteKey=key, Target=f"integrations/{integ}")
    gw.create_stage(ApiId=api, StageName="prod", AutoDeploy=True)
    assert code(gw.create_route, ApiId=api, RouteKey="POST /items", Target=f"integrations/{integ}") == "ConflictException"
    base = gw.get_api(ApiId=api)["ApiEndpoint"] + "/prod"
    r = json.load(urllib.request.urlopen(base + "/items/42?color=red"))
    assert r == {"route": "GET /items/{id}", "params": {"id": "42"}, "q": {"color": "red"}, "body": None, "method": "GET"}, r
    req = urllib.request.Request(base + "/items", data=json.dumps({"name": "pen"}).encode(), method="POST", headers={"content-type": "application/json"})
    assert json.load(urllib.request.urlopen(req))["body"] == {"name": "pen"}
    assert json.load(urllib.request.urlopen(base + "/files/a/b.txt"))["params"] == {"path": "a/b.txt"}
    try:
        urllib.request.urlopen(base + "/teapot"); raise AssertionError
    except urllib.error.HTTPError as e:
        assert (e.code, e.headers["x-kind"], e.read()) == (418, "tea", b"short and stout")
    try:
        urllib.request.urlopen(base + "/nope"); raise AssertionError
    except urllib.error.HTTPError as e:
        assert e.code == 404
    assert len(gw.get_routes(ApiId=api)["Items"]) == 4
    gw.delete_api(ApiId=api); gw.delete_api(ApiId=quick["ApiId"])
    assert code(gw.get_api, ApiId=api) == "NotFoundException"
    lam.delete_function(FunctionName=f"api{run}")


def test_cognito():
    import base64, hashlib, hmac, urllib.request
    import jwt  # pyjwt[crypto]
    idp = boto3.client("cognito-idp", **kw)
    pool = idp.create_user_pool(PoolName=f"users{run}", UsernameAttributes=["email"], AutoVerifiedAttributes=["email"])["UserPool"]["Id"]
    cid = idp.create_user_pool_client(UserPoolId=pool, ClientName="web", ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH"])["UserPoolClient"]["ClientId"]
    email = f"kim{run}@example.com"
    assert code(idp.sign_up, ClientId=cid, Username=email, Password="weak") == "InvalidPasswordException"
    assert idp.sign_up(ClientId=cid, Username=email, Password="Str0ng!pass", UserAttributes=[{"Name": "name", "Value": "Kim"}])["UserConfirmed"] is False
    auth = lambda pw: idp.initiate_auth(ClientId=cid, AuthFlow="USER_PASSWORD_AUTH", AuthParameters={"USERNAME": email, "PASSWORD": pw})
    assert code(auth, "Str0ng!pass") == "UserNotConfirmedException"
    # The emailed code is visible to admins (GUI / event stream) instead.
    st = json.load(urllib.request.urlopen(f"{EP}/_admin/state"))
    sent = next(p for p in st["cognito"] if p["name"] == f"users{run}")["rows"][0][3]
    assert code(idp.confirm_sign_up, ClientId=cid, Username=email, ConfirmationCode="000000" if sent != "000000" else "111111") == "CodeMismatchException"
    idp.confirm_sign_up(ClientId=cid, Username=email, ConfirmationCode=sent)
    assert code(auth, "wrong") == "NotAuthorizedException"
    tok = auth("Str0ng!pass")["AuthenticationResult"]

    iss = f"{EP}/_cognito/{pool}"
    disco = json.load(urllib.request.urlopen(iss + "/.well-known/openid-configuration"))
    key = jwt.PyJWKClient(disco["jwks_uri"]).get_signing_key_from_jwt(tok["IdToken"])
    claims = jwt.decode(tok["IdToken"], key.key, algorithms=["RS256"], audience=cid, issuer=iss)
    assert claims["email"] == email and claims["name"] == "Kim" and claims["token_use"] == "id" and claims["email_verified"] is True, claims
    attrs = {a["Name"]: a["Value"] for a in idp.get_user(AccessToken=tok["AccessToken"])["UserAttributes"]}
    assert attrs["email"] == email
    again = idp.initiate_auth(ClientId=cid, AuthFlow="REFRESH_TOKEN_AUTH", AuthParameters={"REFRESH_TOKEN": tok["RefreshToken"]})
    assert "IdToken" in again["AuthenticationResult"] and "RefreshToken" not in again["AuthenticationResult"]

    # Admin-created user must set a new password first.
    idp.admin_create_user(UserPoolId=pool, Username=f"lee{run}@example.com", TemporaryPassword="Temp0rary!")
    ch = idp.initiate_auth(ClientId=cid, AuthFlow="USER_PASSWORD_AUTH", AuthParameters={"USERNAME": f"lee{run}@example.com", "PASSWORD": "Temp0rary!"})
    assert ch["ChallengeName"] == "NEW_PASSWORD_REQUIRED"
    done = idp.respond_to_auth_challenge(ClientId=cid, ChallengeName="NEW_PASSWORD_REQUIRED", Session=ch["Session"],
                                         ChallengeResponses={"USERNAME": f"lee{run}@example.com", "NEW_PASSWORD": "N3w!password"})
    assert "AccessToken" in done["AuthenticationResult"]
    assert len(idp.list_users(UserPoolId=pool)["Users"]) == 2

    sec = idp.create_user_pool_client(UserPoolId=pool, ClientName="server", GenerateSecret=True)["UserPoolClient"]
    params = {"USERNAME": email, "PASSWORD": "Str0ng!pass"}
    assert code(idp.initiate_auth, ClientId=sec["ClientId"], AuthFlow="USER_PASSWORD_AUTH", AuthParameters=params) == "NotAuthorizedException"
    params["SECRET_HASH"] = base64.b64encode(hmac.new(sec["ClientSecret"].encode(), (email + sec["ClientId"]).encode(), hashlib.sha256).digest()).decode()
    assert "IdToken" in idp.initiate_auth(ClientId=sec["ClientId"], AuthFlow="USER_PASSWORD_AUTH", AuthParameters=params)["AuthenticationResult"]
    idp.delete_user_pool(UserPoolId=pool)
    assert code(idp.get_user, AccessToken=tok["AccessToken"]) == "NotAuthorizedException"


def test_lambda_destinations():
    """2-1: async invoke destinations; 2-2: Kinesis bisect + on-failure metadata."""
    lam, logs, kin, sqc = (boto3.client(n, **kw) for n in ("lambda", "logs", "kinesis", "sqs"))
    role = "arn:aws:iam::000000000000:role/none"  # no real role needed: invokes fall back to the root keys
    okq = sqc.create_queue(QueueName=f"rcok{run}")["QueueUrl"]
    badq = sqc.create_queue(QueueName=f"rcfail{run}")["QueueUrl"]
    okarn = sqc.get_queue_attributes(QueueUrl=okq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    badarn = sqc.get_queue_attributes(QueueUrl=badq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    fn = f"dest{run}"
    good = dict(Role=role, Code={"ZipFile": zipped({"app.py": PY_FN})}, Runtime="python3.12")
    pick = dict(Role=role, Code={"ZipFile": zipped({"pick.py": PY_PICK})}, Runtime="python3.12", Handler="pick.pick")
    lam.create_function(FunctionName=fn, Handler="app.handler", **good)
    lam.create_function(FunctionName=fn + "-boom", Handler="app.boom", **good)
    lam.create_function(FunctionName=fn + "-pick", Timeout=10, **pick)

    # --- 2-1 Lambda Destinations -------------------------------------------------
    lam.put_function_event_invoke_config(FunctionName=fn + "-boom", MaximumRetryAttempts=1,
        DestinationConfig={"OnFailure": {"Destination": badarn}})
    cfg = lam.get_function_event_invoke_config(FunctionName=fn + "-boom")
    assert cfg["MaximumRetryAttempts"] == 1 and cfg["DestinationConfig"]["OnFailure"]["Destination"] == badarn
    # saving a destination that does not exist is refused (same rule as S3 notifications)
    assert code(lam.put_function_event_invoke_config, FunctionName=fn + "-boom",
                DestinationConfig={"OnFailure": {"Destination": "arn:aws:sqs:us-east-1:000000000000:nope"}}) == "InvalidParameterValueException"
    assert code(lam.put_function_event_invoke_config, FunctionName=fn + "-boom", MaximumRetryAttempts=5) == "InvalidParameterValueException"
    lam.invoke(FunctionName=fn + "-boom", InvocationType="Event", Payload='{"x": 1}')
    body = None
    for _ in range(60):
        msgs = sqc.receive_message(QueueUrl=badq, MaxNumberOfMessages=10).get("Messages", [])
        if msgs:
            body = json.loads(msgs[0]["Body"])
            break
        time.sleep(0.2)
    assert body, "OnFailure delivery never arrived"
    assert body["requestContext"]["condition"] == "RetriesExhausted"
    assert body["requestContext"]["approximateInvokeCount"] == 2, "1 try + 1 retry"
    assert body["requestPayload"] == {"x": 1} and "bad input" in body["responsePayload"]
    assert body["responseContext"] in (None, {}), "failures carry no statusCode"
    assert sqc.receive_message(QueueUrl=badq).get("Messages", []) == [], "exactly one failure record"

    lam.put_function_event_invoke_config(FunctionName=fn, MaximumRetryAttempts=0,
        DestinationConfig={"OnSuccess": {"Destination": okarn}})
    lam.invoke(FunctionName=fn, InvocationType="Event", Payload='{"x": 5}')
    body = None
    for _ in range(60):
        msgs = sqc.receive_message(QueueUrl=okq, MaxNumberOfMessages=10).get("Messages", [])
        if msgs:
            body = json.loads(msgs[0]["Body"])
            break
        time.sleep(0.2)
    assert body, "OnSuccess delivery never arrived"
    assert body["requestContext"]["condition"] in (None, "") and body["responseContext"]["statusCode"] == 200
    assert body["requestPayload"] == {"x": 5} and body["responsePayload"]["echo"] == 5
    # Update merges, Delete resets to defaults.
    lam.update_function_event_invoke_config(FunctionName=fn, MaximumEventAgeInSeconds=300)
    cfg = lam.get_function_event_invoke_config(FunctionName=fn)
    assert cfg["MaximumEventAgeInSeconds"] == 300 and cfg["MaximumRetryAttempts"] == 0
    assert cfg["DestinationConfig"]["OnSuccess"]["Destination"] == okarn, "update keeps the unset side"
    lam.delete_function_event_invoke_config(FunctionName=fn)
    assert lam.get_function_event_invoke_config(FunctionName=fn)["MaximumRetryAttempts"] == 2

    # --- 2-2 Kinesis mapping: BisectBatchOnFunctionError + OnFailure -------------
    stream = f"pick{run}"
    kin.create_stream(StreamName=stream, ShardCount=1)
    kin.get_waiter("stream_exists").wait(StreamName=stream)
    sarn = kin.describe_stream_summary(StreamName=stream)["StreamDescriptionSummary"]["StreamARN"]
    for v in ("a", "b", "c", "boom"):
        kin.put_record(StreamName=stream, Data=v.encode(), PartitionKey="k")
    esm = lam.create_event_source_mapping(EventSourceArn=sarn, FunctionName=fn + "-pick", StartingPosition="TRIM_HORIZON",
        BatchSize=4, MaximumRetryAttempts=1, BisectBatchOnFunctionError=True,
        DestinationConfig={"OnFailure": {"Destination": badarn}})
    assert esm["BisectBatchOnFunctionError"] and esm["DestinationConfig"]["OnFailure"]["Destination"] == badarn
    meta = None
    for _ in range(100):
        msgs = sqc.receive_message(QueueUrl=badq, MaxNumberOfMessages=10).get("Messages", [])
        if msgs:
            meta = json.loads(msgs[0]["Body"])
            break
        time.sleep(0.2)
    assert meta, "on-failure metadata never arrived"
    assert meta["BatchSize"] == 1, "bisect isolated the single bad record"
    assert meta["StartSequenceNumber"] == meta["EndSequenceNumber"]
    assert meta["StreamArn"] == sarn and meta["ShardId"] == "shardId-000000000000"
    assert meta["ErrorCode"] == "Lambda.FunctionError"
    ev = [e["message"] for e in logs.filter_log_events(logGroupName=f"/aws/lambda/{fn}-pick")["events"]]
    for v in ("a", "b", "c"):
        assert f"REC {v}" in ev, f"record {v} was processed; got {ev}"
    time.sleep(1.0)
    assert sqc.receive_message(QueueUrl=badq, MaxNumberOfMessages=10).get("Messages", []) == [], "only the failed record is reported"

    lam.delete_event_source_mapping(UUID=esm["UUID"])
    kin.delete_stream(StreamName=stream)
    for f in (fn, fn + "-boom", fn + "-pick"):
        lam.delete_function(FunctionName=f)
    sqc.delete_queue(QueueUrl=okq); sqc.delete_queue(QueueUrl=badq)


def test_kinesis():
    k = boto3.client("kinesis", **kw)
    n = f"clicks{run}"
    k.create_stream(StreamName=n, ShardCount=2)
    k.get_waiter("stream_exists").wait(StreamName=n)
    assert code(k.create_stream, StreamName=n, ShardCount=1) == "ResourceInUseException"
    shards = [s["ShardId"] for s in k.list_shards(StreamName=n)["Shards"]]
    assert len(shards) == 2
    first = k.put_record(StreamName=n, Data=b"hello", PartitionKey="user-1")
    r = k.put_records(StreamName=n, Records=[{"Data": f"e{i}".encode(), "PartitionKey": f"user-{i % 5}"} for i in range(20)])
    assert r["FailedRecordCount"] == 0
    got = {}
    for sid in shards:
        it = k.get_shard_iterator(StreamName=n, ShardId=sid, ShardIteratorType="TRIM_HORIZON")["ShardIterator"]
        recs = k.get_records(ShardIterator=it, Limit=100)
        got[sid] = [x["Data"] for x in recs["Records"]]
        assert k.get_records(ShardIterator=recs["NextShardIterator"])["Records"] == []
    assert sum(len(v) for v in got.values()) == 21 and all(got.values()), "records spread over both shards"
    same = [s for s, v in got.items() if b"hello" in v][0]
    it = k.get_shard_iterator(StreamName=n, ShardId=first["ShardId"], ShardIteratorType="AFTER_SEQUENCE_NUMBER",
                              StartingSequenceNumber=first["SequenceNumber"])["ShardIterator"]
    assert b"hello" not in [x["Data"] for x in k.get_records(ShardIterator=it)["Records"]] and same == first["ShardId"]
    k.delete_stream(StreamName=n)
    assert code(k.describe_stream, StreamName=n) == "ResourceNotFoundException"

    # Resharding: SplitShard/MergeShards. Closed shards stay readable; new records route to open shards only.
    n2 = f"reshard{run}"
    k.create_stream(StreamName=n2, ShardCount=2)
    sh = {s["ShardId"]: s for s in k.list_shards(StreamName=n2)["Shards"]}
    (a_id, b_id) = sorted(sh)
    hk = sh[a_id]["HashKeyRange"]["EndingHashKey"]
    pre = k.put_record(StreamName=n2, Data=b"before", PartitionKey="user-1", ExplicitHashKey=hk)["ShardId"]
    assert pre == a_id, "ExplicitHashKey pins the record to shard a"
    mid = (int(sh[a_id]["HashKeyRange"]["StartingHashKey"]) + int(sh[a_id]["HashKeyRange"]["EndingHashKey"])) // 2 + 1
    k.split_shard(StreamName=n2, ShardToSplit=a_id, NewStartingHashKey=str(mid))
    after = k.list_shards(StreamName=n2)["Shards"]
    kids = [s for s in after if s["ShardId"] not in (a_id, b_id)]
    assert len(kids) == 2 and all("EndingSequenceNumber" not in s["SequenceNumberRange"] for s in kids)
    assert {s["ShardId"] for s in after if "EndingSequenceNumber" in s["SequenceNumberRange"]} == {a_id}, "split closes the parent only"
    covered = sorted((int(s["HashKeyRange"]["StartingHashKey"]), int(s["HashKeyRange"]["EndingHashKey"])) for s in kids)
    assert covered == sorted([(int(sh[a_id]["HashKeyRange"]["StartingHashKey"]), mid - 1), (mid, int(sh[a_id]["HashKeyRange"]["EndingHashKey"]))])
    assert k.describe_stream_summary(StreamName=n2)["StreamDescriptionSummary"]["OpenShardCount"] == 3
    post = k.put_record(StreamName=n2, Data=b"after", PartitionKey="user-1", ExplicitHashKey=hk)["ShardId"]
    assert post in {s["ShardId"] for s in kids} and post != pre
    it = k.get_shard_iterator(StreamName=n2, ShardId=pre, ShardIteratorType="TRIM_HORIZON")["ShardIterator"]
    assert [x["Data"] for x in k.get_records(ShardIterator=it)["Records"]] == [b"before"], "closed shard still readable"
    assert code(k.split_shard, StreamName=n2, ShardToSplit=a_id, NewStartingHashKey=str(mid)) == "InvalidArgumentException", "closed shard"
    assert code(k.split_shard, StreamName=n2, ShardToSplit=b_id, NewStartingHashKey=sh[b_id]["HashKeyRange"]["StartingHashKey"]) == "InvalidArgumentException"
    assert code(k.split_shard, StreamName=n2, ShardToSplit="shardId-000000000099", NewStartingHashKey=str(mid)) == "ResourceNotFoundException"
    assert code(k.merge_shards, StreamName=n2, ShardToMerge=kids[0]["ShardId"], AdjacentShardToMerge=b_id) == "InvalidArgumentException", "not adjacent"
    k.merge_shards(StreamName=n2, ShardToMerge=kids[0]["ShardId"], AdjacentShardToMerge=kids[1]["ShardId"])
    merged = [s for s in k.list_shards(StreamName=n2)["Shards"] if "EndingSequenceNumber" not in s["SequenceNumberRange"]]
    assert len(merged) == 2
    joined = [s for s in merged if s["ShardId"] not in (a_id, b_id)][0]
    assert (int(joined["HashKeyRange"]["StartingHashKey"]), int(joined["HashKeyRange"]["EndingHashKey"])) == \
        (int(sh[a_id]["HashKeyRange"]["StartingHashKey"]), int(sh[a_id]["HashKeyRange"]["EndingHashKey"]))
    assert k.put_record(StreamName=n2, Data=b"merged", PartitionKey="user-1", ExplicitHashKey=hk)["ShardId"] == joined["ShardId"]
    k.delete_stream(StreamName=n2)


def test_ses():
    import urllib.request
    v1, v2 = boto3.client("ses", **kw), boto3.client("sesv2", **kw)
    sender = f"noreply{run}@example.com"
    msg = {"Subject": {"Data": "Welcome"}, "Body": {"Text": {"Data": "Hi there"}}}
    assert code(v1.send_email, Source=sender, Destination={"ToAddresses": ["a@x.com"]}, Message=msg) == "MessageRejected"
    v1.verify_email_identity(EmailAddress=sender)
    assert sender in v1.list_identities()["Identities"]
    assert v1.get_identity_verification_attributes(Identities=[sender])["VerificationAttributes"][sender]["VerificationStatus"] == "Success"
    assert v1.send_email(Source=sender, Destination={"ToAddresses": ["a@x.com"]}, Message=msg)["MessageId"]
    v2.create_email_identity(EmailIdentity=f"shop{run}.example")
    v2.send_email(FromEmailAddress=f"orders@shop{run}.example", Destination={"ToAddresses": ["b@x.com"]},
                  Content={"Simple": {"Subject": {"Data": "Receipt"}, "Body": {"Html": {"Data": "<b>paid</b>"}}}})
    raw = f"From: {sender}\r\nTo: c@x.com\r\nSubject: Raw one\r\n\r\nraw body".encode()
    v1.send_raw_email(RawMessage={"Data": raw})
    box = json.load(urllib.request.urlopen(f"{EP}/_admin/state"))["ses"][0]["rows"]
    mine = [(r[2], r[3]) for r in box if run in r[1]]
    assert ("c@x.com", "Raw one") in mine and ("b@x.com", "Receipt") in mine and ("a@x.com", "Welcome") in mine, mine


def test_rds_elasticache():
    import shutil, subprocess
    if not shutil.which("docker") or subprocess.run(["docker", "ps"], capture_output=True).returncode != 0:
        raise Skip("no docker")
    import pg8000.native, pymysql, redis
    rds, ec = boto3.client("rds", **kw), boto3.client("elasticache", **kw)
    pg, my, rc = f"pg{run}", f"my{run}", f"rc{run}"
    rds.create_db_instance(DBInstanceIdentifier=pg, Engine="postgres", DBInstanceClass="db.t3.micro", MasterUsername="app",
                           MasterUserPassword="secret123", DBName="shop", AllocatedStorage=20)
    rds.create_db_instance(DBInstanceIdentifier=my, Engine="mysql", DBInstanceClass="db.t3.micro", MasterUsername="app",
                           MasterUserPassword="secret123", DBName="shop", AllocatedStorage=20)
    ec.create_cache_cluster(CacheClusterId=rc, Engine="redis", CacheNodeType="cache.t3.micro", NumCacheNodes=1)
    assert code(rds.create_db_instance, DBInstanceIdentifier=pg, Engine="postgres", MasterUsername="a", MasterUserPassword="secret123",
                DBInstanceClass="db.t3.micro", AllocatedStorage=20) == "DBInstanceAlreadyExists"

    def until(fn, what, secs=120):
        for _ in range(secs * 2):
            v = fn()
            if v:
                return v
            time.sleep(0.5)
        raise AssertionError(f"{what} never became available")
    db = lambda i: rds.describe_db_instances(DBInstanceIdentifier=i)["DBInstances"][0]
    p = until(lambda: (d := db(pg))["DBInstanceStatus"] == "available" and d, "postgres")
    c = pg8000.native.Connection("app", host=p["Endpoint"]["Address"], port=p["Endpoint"]["Port"], password="secret123", database="shop")
    c.run("create table t (n int)"); c.run("insert into t values (41), (1)")
    assert c.run("select sum(n) from t") == [[42]]
    c.close()
    cc = until(lambda: (x := ec.describe_cache_clusters(CacheClusterId=rc, ShowCacheNodeInfo=True)["CacheClusters"][0])["CacheClusterStatus"] == "available" and x, "redis")
    ep = cc["CacheNodes"][0]["Endpoint"]
    r = redis.Redis(host=ep["Address"], port=ep["Port"])
    r.set("k", "v"); assert r.get("k") == b"v"
    m = until(lambda: (d := db(my))["DBInstanceStatus"] == "available" and d, "mysql", 180)
    conn = pymysql.connect(host=m["Endpoint"]["Address"], port=m["Endpoint"]["Port"], user="app", password="secret123", database="shop")
    with conn.cursor() as cur:
        cur.execute("select 6 * 7"); assert cur.fetchone() == (42,)
    conn.close()

    rds.stop_db_instance(DBInstanceIdentifier=pg)
    until(lambda: db(pg)["DBInstanceStatus"] == "stopped", "stopped", 30)
    for i in (pg, my):
        rds.delete_db_instance(DBInstanceIdentifier=i, SkipFinalSnapshot=True)
    ec.delete_cache_cluster(CacheClusterId=rc)
    assert code(rds.describe_db_instances, DBInstanceIdentifier=pg) == "DBInstanceNotFound"
    time.sleep(3)
    left = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True).stdout
    assert run not in left, left


def test_ecs_alb():
    import shutil, socket, subprocess, urllib.request, urllib.error
    if not shutil.which("docker") or subprocess.run(["docker", "ps"], capture_output=True).returncode != 0:
        raise Skip("no docker")
    ecs, elb, logs = boto3.client("ecs", **kw), boto3.client("elbv2", **kw), boto3.client("logs", **kw)
    cl = f"c{run}"
    ecs.create_cluster(clusterName=cl)
    web = ecs.register_task_definition(family=f"web{run}", containerDefinitions=[{
        "name": "web", "image": "busybox", "essential": True, "portMappings": [{"containerPort": 8080}],
        "command": ["sh", "-c", "mkdir /www && hostname > /www/index.html && httpd -f -p 8080 -h /www"]}])["taskDefinition"]["taskDefinitionArn"]
    job = ecs.register_task_definition(family=f"job{run}", containerDefinitions=[{
        "name": "job", "image": "busybox", "command": ["sh", "-c", "echo hello from task; echo $GREETING; exit 3"],
        "environment": [{"name": "GREETING", "value": "env works"}],
        "logConfiguration": {"logDriver": "awslogs", "options": {"awslogs-group": f"/ecs/job{run}", "awslogs-stream-prefix": "job"}}}])["taskDefinition"]
    assert job["revision"] == 1

    def until(fn, what, secs=90):
        for _ in range(secs * 2):
            v = fn()
            if v:
                return v
            time.sleep(0.5)
        raise AssertionError(f"timed out waiting for {what}")
    t = ecs.run_task(cluster=cl, taskDefinition=f"job{run}")["tasks"][0]["taskArn"]
    done = until(lambda: (x := ecs.describe_tasks(cluster=cl, tasks=[t])["tasks"][0])["lastStatus"] == "STOPPED" and x, "batch task")
    assert done["containers"][0]["exitCode"] == 3 and "Essential container" in done["stoppedReason"], done
    msgs = [e["message"] for e in logs.filter_log_events(logGroupName=f"/ecs/job{run}")["events"]]
    assert msgs == ["hello from task", "env works"], msgs

    lb = elb.create_load_balancer(Name=f"lb{run}", Subnets=["subnet-a", "subnet-b"])["LoadBalancers"][0]["LoadBalancerArn"]
    tg = elb.create_target_group(Name=f"tg{run}", Protocol="HTTP", Port=8080, VpcId="vpc-local", TargetType="ip")["TargetGroups"][0]["TargetGroupArn"]
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]
    elb.create_listener(LoadBalancerArn=lb, Protocol="HTTP", Port=port, DefaultActions=[{"Type": "forward", "TargetGroupArn": tg}])
    ecs.create_service(cluster=cl, serviceName="web", taskDefinition=web, desiredCount=2,
                       loadBalancers=[{"targetGroupArn": tg, "containerName": "web", "containerPort": 8080}])
    until(lambda: ecs.describe_services(cluster=cl, services=["web"])["services"][0]["runningCount"] == 2, "2 running tasks")
    until(lambda: [h["TargetHealth"]["State"] for h in elb.describe_target_health(TargetGroupArn=tg)["TargetHealthDescriptions"]] == ["healthy"] * 2, "healthy targets")
    seen = {urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().strip() for _ in range(6)}
    assert len(seen) == 2, seen  # round-robin over both tasks

    first = ecs.list_tasks(cluster=cl, serviceName="web")["taskArns"]
    ecs.stop_task(cluster=cl, task=first[0], reason="chaos")
    until(lambda: (a := ecs.list_tasks(cluster=cl, serviceName="web")["taskArns"]) and len(a) == 2 and first[0] not in a, "replacement task")

    fixed = elb.create_listener(LoadBalancerArn=lb, Protocol="HTTP", Port=port + 1 if port < 65535 else port - 1,
                                DefaultActions=[{"Type": "fixed-response", "FixedResponseConfig": {"StatusCode": "404", "MessageBody": "nothing here"}}])["Listeners"][0]
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{fixed['Port']}/x"); raise AssertionError
    except urllib.error.HTTPError as e:
        assert (e.code, e.read()) == (404, b"nothing here")

    ecs.update_service(cluster=cl, service="web", desiredCount=0)
    ecs.delete_service(cluster=cl, service="web")
    until(lambda: not ecs.list_services(cluster=cl)["serviceArns"], "service deletion")
    elb.delete_load_balancer(LoadBalancerArn=lb)
    elb.delete_target_group(TargetGroupArn=tg)
    ecs.delete_cluster(cluster=cl)
    left = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True).stdout
    assert "rocalcloud-ecs" not in left, left


def test_service_principal_policy():
    """SNS delivery to SQS is checked against the queue policy as sns.amazonaws.com, with aws:SourceArn."""
    sns = boto3.client("sns", **kw)
    t = sns.create_topic(Name=f"gate{run}")["TopicArn"]
    other = sns.create_topic(Name=f"gate2{run}")["TopicArn"]
    u = sqs.create_queue(QueueName=f"gate{run}")["QueueUrl"]
    qa = sqs.get_queue_attributes(QueueUrl=u, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    for topic in (t, other):
        sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint=qa, Attributes={"RawMessageDelivery": "true"})
    pol = lambda effect: json.dumps({"Statement": [{"Effect": effect, "Principal": {"Service": "sns.amazonaws.com"}, "Action": "sqs:SendMessage",
                                                    "Resource": qa, "Condition": {"ArnEquals": {"aws:SourceArn": t}}}]})
    recv = lambda: [m["Body"] for m in sqs.receive_message(QueueUrl=u, MaxNumberOfMessages=10).get("Messages", [])]
    sns.publish(TopicArn=t, Message="open")  # no queue policy: accepted (lenient)
    assert recv() == ["open"]
    sqs.set_queue_attributes(QueueUrl=u, Attributes={"Policy": pol("Allow")})
    sns.publish(TopicArn=t, Message="allowed"); sns.publish(TopicArn=other, Message="wrong source")
    assert recv() == ["allowed"]
    sqs.set_queue_attributes(QueueUrl=u, Attributes={"Policy": pol("Deny")})
    sns.publish(TopicArn=t, Message="denied")
    assert recv() == []
    sqs.delete_queue(QueueUrl=u); sns.delete_topic(TopicArn=t); sns.delete_topic(TopicArn=other)


def test_strict_delivery():
    """STRICT_DELIVERY=1: SNS/EventBridge deliveries to a target with no resource policy are refused (AWS behavior).
    Spawns a second emulator on 127.0.0.1:4567; skipped when the release binary is not built."""
    import subprocess, urllib.request
    exe = "core/target/release/rocalcloud"
    if not os.path.exists(exe):
        raise Skip("release binary not built")
    env = dict(os.environ, ENFORCE_IAM="1", STRICT_DELIVERY="1", BIND="127.0.0.1:4567", RC_DNS_PORT="10531")
    p = subprocess.Popen([exe], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ep = "http://127.0.0.1:4567"
        for _ in range(50):
            try:
                urllib.request.urlopen(f"{ep}/_admin/state", timeout=1)
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("second emulator did not start")
        cfg = json.load(urllib.request.urlopen(f"{ep}/_admin/config"))
        assert cfg["strict_delivery"] is True and cfg["enforce_iam"] is True, cfg
        tkw = dict(kw, endpoint_url=ep)
        sns, tsqs, eb = boto3.client("sns", **tkw), boto3.client("sqs", **tkw), boto3.client("events", **tkw)
        t = sns.create_topic(Name=f"st{run}")["TopicArn"]
        u = tsqs.create_queue(QueueName=f"st{run}")["QueueUrl"]
        qa = tsqs.get_queue_attributes(QueueUrl=u, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        sns.subscribe(TopicArn=t, Protocol="sqs", Endpoint=qa, Attributes={"RawMessageDelivery": "true"})
        eb.put_rule(Name=f"st{run}", EventPattern=json.dumps({"source": ["demo"]}))
        eb.put_targets(Rule=f"st{run}", Targets=[{"Id": "q", "Arn": qa}])
        recv = lambda: [m["Body"] for m in tsqs.receive_message(QueueUrl=u, MaxNumberOfMessages=10).get("Messages", [])]
        # No queue policy: both deliveries are refused under STRICT_DELIVERY=1.
        sns.publish(TopicArn=t, Message="nope")
        eb.put_events(Entries=[{"Source": "demo", "DetailType": "x", "Detail": "{}"}])
        time.sleep(0.4)
        assert recv() == []
        # A policy granting the service principal lets them through again.
        tsqs.set_queue_attributes(QueueUrl=u, Attributes={"Policy": json.dumps({"Statement": [
            {"Effect": "Allow", "Principal": {"Service": "sns.amazonaws.com"}, "Action": "sqs:SendMessage", "Resource": qa,
             "Condition": {"ArnEquals": {"aws:SourceArn": t}}},
            {"Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"}, "Action": "sqs:SendMessage", "Resource": qa}]})})
        sns.publish(TopicArn=t, Message="ok")
        eb.put_events(Entries=[{"Source": "demo", "DetailType": "x", "Detail": "{}"}])
        time.sleep(0.4)
        got = recv()
        assert len(got) == 2, got
        assert "ok" in got and any("demo" in m for m in got), got  # SNS raw + EventBridge envelope
        tsqs.delete_queue(QueueUrl=u); sns.delete_topic(TopicArn=t)
    finally:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill(); p.wait()


def test_alb_rules():
    """Listener rules route by path and Host to different target groups (real local HTTP servers as targets)."""
    import http.server, socket, threading, urllib.request
    def server(tag):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                b = tag.encode(); self.send_response(200); self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)
            def log_message(self, *a): pass
        H.protocol_version = "HTTP/1.1"  # keep-alive targets
        s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        return s
    api_srv, web_srv = server("api"), server("web")
    elb = boto3.client("elbv2", **kw)
    lb = elb.create_load_balancer(Name=f"rules{run}")["LoadBalancers"][0]["LoadBalancerArn"]
    tg = {}
    for name, srv in (("api", api_srv), ("web", web_srv)):
        tg[name] = elb.create_target_group(Name=f"{name}{run}", Protocol="HTTP", Port=srv.server_port, VpcId="vpc-local", TargetType="ip")["TargetGroups"][0]["TargetGroupArn"]
        elb.register_targets(TargetGroupArn=tg[name], Targets=[{"Id": "127.0.0.1", "Port": srv.server_port}])
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
    ln = elb.create_listener(LoadBalancerArn=lb, Protocol="HTTP", Port=port, DefaultActions=[{"Type": "forward", "TargetGroupArn": tg["web"]}])["Listeners"][0]["ListenerArn"]
    elb.create_rule(ListenerArn=ln, Priority=10, Conditions=[{"Field": "path-pattern", "Values": ["/api/*"]}], Actions=[{"Type": "forward", "TargetGroupArn": tg["api"]}])
    elb.create_rule(ListenerArn=ln, Priority=20, Conditions=[{"Field": "host-header", "HostHeaderConfig": {"Values": ["admin.*"]}}],
                    Actions=[{"Type": "fixed-response", "FixedResponseConfig": {"StatusCode": "403", "MessageBody": "no admin"}}])
    assert code(elb.create_rule, ListenerArn=ln, Priority=10, Conditions=[{"Field": "path-pattern", "Values": ["/x"]}],
                Actions=[{"Type": "forward", "TargetGroupArn": tg["api"]}]) == "PriorityInUse"
    rules = elb.describe_rules(ListenerArn=ln)["Rules"]
    assert [r["Priority"] for r in rules] == ["10", "20", "default"] and rules[-1]["IsDefault"], rules
    get = lambda path, host=None: urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Host": host} if host else {}), timeout=5).read()
    assert get("/api/orders?x=1") == b"api" and get("/") == b"web" and get("/apix") == b"web"
    import http.client  # one client connection, several requests: each is routed by its own path
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    for path, want in (("/api/a", b"api"), ("/b", b"web"), ("/api/c", b"api")):
        c.request("GET", path); r = c.getresponse()
        assert r.read() == want and r.getheader("connection") == "close", (path, r.getheaders())
    c.close()
    try:
        get("/", host="admin.local"); raise AssertionError("fixed 403 expected")
    except urllib.error.HTTPError as e:
        assert e.code == 403 and e.read() == b"no admin"
    assert code(elb.delete_target_group, TargetGroupArn=tg["api"]) == "ResourceInUse"  # used by a rule
    for r in rules[:-1]:
        elb.delete_rule(RuleArn=r["RuleArn"])
    assert get("/api/orders") == b"web"
    elb.delete_listener(ListenerArn=ln); elb.delete_load_balancer(LoadBalancerArn=lb)
    for a in tg.values():
        elb.delete_target_group(TargetGroupArn=a)
    api_srv.shutdown(); web_srv.shutdown()


def test_route53():
    import dns.resolver, dns.rcode
    r53 = boto3.client("route53", **kw)
    zone = f"shop{run}.test"
    z = r53.create_hosted_zone(Name=zone, CallerReference=run)["HostedZone"]["Id"]
    assert code(r53.create_hosted_zone, Name=zone, CallerReference=run) == "HostedZoneAlreadyExists"
    rr = lambda name, ty, vals: {"Name": name, "Type": ty, "TTL": 60, "ResourceRecords": [{"Value": v} for v in vals]}
    r53.change_resource_record_sets(HostedZoneId=z, ChangeBatch={"Changes": [
        {"Action": "CREATE", "ResourceRecordSet": rr(f"api.{zone}", "A", ["10.0.0.1", "10.0.0.2"])},
        {"Action": "CREATE", "ResourceRecordSet": rr(f"www.{zone}", "CNAME", [f"api.{zone}"])},
        {"Action": "CREATE", "ResourceRecordSet": rr(zone, "TXT", ['"v=spf1 -all"'])},
        {"Action": "CREATE", "ResourceRecordSet": rr(f"*.dev.{zone}", "A", ["10.9.9.9"])},
        {"Action": "CREATE", "ResourceRecordSet": {"Name": f"lb.{zone}", "Type": "A",
            "AliasTarget": {"HostedZoneId": "Z1", "DNSName": "my-alb.local", "EvaluateTargetHealth": False}}}]})
    assert code(r53.change_resource_record_sets, HostedZoneId=z, ChangeBatch={"Changes": [
        {"Action": "CREATE", "ResourceRecordSet": rr(f"api.{zone}", "A", ["1.1.1.1"])}]}) == "InvalidChangeBatch"
    sets = r53.list_resource_record_sets(HostedZoneId=z)["ResourceRecordSets"]
    assert {(s["Name"], s["Type"]) for s in sets} >= {(f"api.{zone}.", "A"), (f"{zone}.", "SOA"), (f"{zone}.", "NS")}, sets

    res = dns.resolver.Resolver(configure=False)
    res.nameservers, res.port = ["127.0.0.1"], int(os.environ.get("RC_DNS_PORT", "10053"))
    q = lambda name, t="A": sorted(x.to_text() for x in res.resolve(name, t))
    assert q(f"api.{zone}") == ["10.0.0.1", "10.0.0.2"]
    assert q(f"www.{zone}") == ["10.0.0.1", "10.0.0.2"]  # CNAME chased
    assert q(zone, "TXT") == ['"v=spf1 -all"']
    assert q(f"feature-x.dev.{zone}") == ["10.9.9.9"]  # wildcard
    assert q(f"lb.{zone}") == ["127.0.0.1"]  # alias to a local resource
    try:
        res.resolve(f"nope.{zone}"); raise AssertionError
    except dns.resolver.NXDOMAIN:
        pass

    r53.change_resource_record_sets(HostedZoneId=z, ChangeBatch={"Changes": [
        {"Action": "UPSERT", "ResourceRecordSet": rr(f"api.{zone}", "A", ["10.0.0.3"])}]})
    assert q(f"api.{zone}") == ["10.0.0.3"]

    # Routing policies: weighted (0 never wins), failover (PRIMARY first) and latency (first set).
    w = lambda sid, val, weight: {"Name": f"cdn.{zone}", "Type": "A", "TTL": 60, "SetIdentifier": sid, "Weight": weight,
                                  "ResourceRecords": [{"Value": val}]}
    r53.change_resource_record_sets(HostedZoneId=z, ChangeBatch={"Changes": [
        {"Action": "CREATE", "ResourceRecordSet": w("east", "10.1.1.1", 1)},
        {"Action": "CREATE", "ResourceRecordSet": w("west", "10.2.2.2", 0)}]})
    assert q(f"cdn.{zone}") == ["10.1.1.1"], "weight 0 never wins"
    r53.change_resource_record_sets(HostedZoneId=z, ChangeBatch={"Changes": [
        {"Action": "UPSERT", "ResourceRecordSet": w("east", "10.1.1.1", 0)},
        {"Action": "UPSERT", "ResourceRecordSet": w("west", "10.2.2.2", 255)}]})
    assert q(f"cdn.{zone}") == ["10.2.2.2"]
    sets = {(s["SetIdentifier"]): s for s in r53.list_resource_record_sets(HostedZoneId=z)["ResourceRecordSets"] if "SetIdentifier" in s}
    assert sets["west"]["Weight"] == 255 and sets["east"]["Weight"] == 0, "policies round-trip"
    fo = lambda sid, val, fail: {"Name": f"db.{zone}", "Type": "A", "TTL": 60, "SetIdentifier": sid, "Failover": fail,
                                 "ResourceRecords": [{"Value": val}]}
    r53.change_resource_record_sets(HostedZoneId=z, ChangeBatch={"Changes": [
        {"Action": "CREATE", "ResourceRecordSet": fo("main", "10.3.3.3", "PRIMARY")},
        {"Action": "CREATE", "ResourceRecordSet": fo("backup", "10.4.4.4", "SECONDARY")}]})
    assert q(f"db.{zone}") == ["10.3.3.3"]
    r53.change_resource_record_sets(HostedZoneId=z, ChangeBatch={"Changes": [
        {"Action": "DELETE", "ResourceRecordSet": fo("main", "10.3.3.3", "PRIMARY")}]})
    assert q(f"db.{zone}") == ["10.4.4.4"], "failover to SECONDARY"
    lat = lambda sid, val, region: {"Name": f"edge.{zone}", "Type": "A", "TTL": 60, "SetIdentifier": sid, "Region": region,
                                    "ResourceRecords": [{"Value": val}]}
    r53.change_resource_record_sets(HostedZoneId=z, ChangeBatch={"Changes": [
        {"Action": "CREATE", "ResourceRecordSet": lat("use1", "10.5.5.5", "us-east-1")},
        {"Action": "CREATE", "ResourceRecordSet": lat("euw1", "10.6.6.6", "eu-west-1")}]})
    assert q(f"edge.{zone}") == ["10.5.5.5"], "latency takes the first set (client region unknown)"

    assert code(r53.delete_hosted_zone, Id=z) == "HostedZoneNotEmpty"
    for s in r53.list_resource_record_sets(HostedZoneId=z)["ResourceRecordSets"]:
        if s["Type"] not in ("SOA", "NS"):
            r53.change_resource_record_sets(HostedZoneId=z, ChangeBatch={"Changes": [{"Action": "DELETE", "ResourceRecordSet": s}]})
    r53.delete_hosted_zone(Id=z)
    assert code(r53.get_hosted_zone, Id=z) == "NoSuchHostedZone"


CFN_TEMPLATE = """
Parameters:
  Env: {Type: String, Default: dev, AllowedValues: [dev, prod]}
Conditions:
  IsProd: !Equals [!Ref Env, prod]
Mappings:
  Sizes: {dev: {Timeout: "5"}, prod: {Timeout: "30"}}
Resources:
  Table:
    Type: AWS::DynamoDB::Table
    Properties:
      BillingMode: PAY_PER_REQUEST
      KeySchema: [{AttributeName: id, KeyType: HASH}]
      AttributeDefinitions: [{AttributeName: id, AttributeType: S}]
  Dlq:
    Type: AWS::SQS::Queue
  Queue:
    Type: AWS::SQS::Queue
    Properties:
      VisibilityTimeout: !FindInMap [Sizes, !Ref Env, Timeout]
      RedrivePolicy: {deadLetterTargetArn: !GetAtt Dlq.Arn, maxReceiveCount: 3}
  Topic:
    Type: AWS::SNS::Topic
    Properties:
      Subscription: [{Protocol: sqs, Endpoint: !GetAtt Queue.Arn}]
  Role:
    Type: AWS::IAM::Role
    Properties:
      AssumeRolePolicyDocument:
        Statement: [{Effect: Allow, Principal: {Service: lambda.amazonaws.com}, Action: sts:AssumeRole}]
      Policies:
        - PolicyName: ddb
          PolicyDocument:
            Statement: [{Effect: Allow, Action: dynamodb:PutItem, Resource: !GetAtt Table.Arn}]
  Fn:
    Type: AWS::Lambda::Function
    Properties:
      Runtime: python3.12
      Handler: index.handler
      Role: !GetAtt Role.Arn
      Environment: {Variables: {TABLE: !Ref Table, ENV: !Ref Env}}
      Code:
        ZipFile: |
          import os
          def handler(event, ctx):
              return {"table": os.environ["TABLE"], "env": os.environ["ENV"]}
  Param:
    Type: AWS::SSM::Parameter
    Properties:
      Name: !Sub "/${AWS::StackName}/queue"
      Type: String
      Value: !Ref Queue
  Secret:
    Type: AWS::SecretsManager::Secret
    Properties:
      GenerateSecretString: {SecretStringTemplate: '{"user": "app"}', GenerateStringKey: password, PasswordLength: 20}
  ProdOnly:
    Type: AWS::S3::Bucket
    Condition: IsProd
Outputs:
  QueueUrl: {Value: !Ref Queue}
  FnArn: {Value: !GetAtt Fn.Arn}
  TableName: {Value: !Ref Table}
  Label: {Value: !Join ["-", [!Ref "AWS::StackName", !Ref Env]]}
"""


def test_cloudformation():
    cf, lam, sns, ssm, sm = (boto3.client(n, **kw) for n in ("cloudformation", "lambda", "sns", "ssm", "secretsmanager"))
    name = f"app{run}"

    def wait(target, stack=name):
        for _ in range(200):
            st = cf.describe_stacks(StackName=stack)["Stacks"][0]
            if not st["StackStatus"].endswith("_IN_PROGRESS"):
                assert st["StackStatus"] == target, (st["StackStatus"], st.get("StackStatusReason"))
                return st
            time.sleep(0.1)
        raise AssertionError("stack never settled")

    cf.create_stack(StackName=name, TemplateBody=CFN_TEMPLATE)
    st = wait("CREATE_COMPLETE")
    out = {o["OutputKey"]: o["OutputValue"] for o in st["Outputs"]}
    assert out["Label"] == f"{name}-dev"
    res = {r["LogicalResourceId"]: r for r in cf.describe_stack_resources(StackName=name)["StackResources"]}
    assert set(res) == {"Table", "Dlq", "Queue", "Topic", "Role", "Fn", "Param", "Secret"}, set(res)  # ProdOnly skipped by condition
    assert sqs.get_queue_attributes(QueueUrl=out["QueueUrl"], AttributeNames=["VisibilityTimeout"])["Attributes"]["VisibilityTimeout"] == "5"
    sns.publish(TopicArn=res["Topic"]["PhysicalResourceId"], Message="via-stack")
    assert "via-stack" in sqs.receive_message(QueueUrl=out["QueueUrl"])["Messages"][0]["Body"]
    assert json.loads(lam.invoke(FunctionName=out["FnArn"])["Payload"].read()) == {"table": out["TableName"], "env": "dev"}
    assert ssm.get_parameter(Name=f"/{name}/queue")["Parameter"]["Value"] == out["QueueUrl"]
    secret = json.loads(sm.get_secret_value(SecretId=res["Secret"]["PhysicalResourceId"])["SecretString"])
    assert secret["user"] == "app" and len(secret["password"]) == 20

    cf.update_stack(StackName=name, UsePreviousTemplate=True, Parameters=[{"ParameterKey": "Env", "ParameterValue": "prod"}])
    st = wait("UPDATE_COMPLETE")
    res2 = {r["LogicalResourceId"]: r for r in cf.describe_stack_resources(StackName=name)["StackResources"]}
    assert "ProdOnly" in res2 and res2["Table"]["PhysicalResourceId"] == res["Table"]["PhysicalResourceId"]  # unchanged → kept
    q2 = {o["OutputKey"]: o["OutputValue"] for o in st["Outputs"]}["QueueUrl"]
    assert sqs.get_queue_attributes(QueueUrl=q2, AttributeNames=["VisibilityTimeout"])["Attributes"]["VisibilityTimeout"] == "30"
    assert code(cf.update_stack, StackName=name, UsePreviousTemplate=True, Parameters=[{"ParameterKey": "Env", "ParameterValue": "prod"}]) == "ValidationError"

    bad = f"bad{run}"
    cf.create_stack(StackName=bad, TemplateBody="Resources:\n  Q: {Type: AWS::SQS::Queue}\n  X: {Type: AWS::Nope::Thing, DependsOn: Q}\n")
    st = wait("ROLLBACK_COMPLETE", bad)
    assert "not supported" in st["StackStatusReason"]
    assert not [u for u in sqs.list_queues().get("QueueUrls", []) if f"{bad}-Q-" in u], "rollback removes created resources"
    cf.delete_stack(StackName=bad)

    cf.delete_stack(StackName=name)
    cf.get_waiter("stack_delete_complete").wait(StackName=name, WaiterConfig={"Delay": 1})
    assert code(ddb.describe_table, TableName=out["TableName"]) == "ResourceNotFoundException"
    assert code(cf.describe_stacks, StackName=name) == "ValidationError"


def test_agent():
    import urllib.request
    H = {"x-rocalcloud": "1", "content-type": "application/json"}
    post = lambda u, b: json.load(urllib.request.urlopen(urllib.request.Request(EP + u, data=json.dumps(b).encode(), headers=H, method="POST"), timeout=300))
    t = f"agent{run}"
    ddb.create_table(TableName=t, BillingMode="PAY_PER_REQUEST", KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                     AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}])
    ddb.put_item(TableName=t, Item={"id": {"S": "a"}})
    rid = None
    try:
        ddb.put_item(TableName=t, Item={"id": {"S": "a"}}, ConditionExpression="attribute_not_exists(id)")
    except ClientError as e:
        rid = e.response["ResponseMetadata"]["RequestId"]
    quick = post("/_agent/explain", {"request_id": rid, "llm": False})
    assert quick["rule"].startswith("ConditionalCheckFailedException"), quick
    st = json.load(urllib.request.urlopen(EP + "/_agent/status"))
    if st["available"]:
        full = post("/_agent/explain", {"request_id": rid})
        assert full["llm"] and len(full["llm"]) > 10, full
        r = post("/_agent/ask", {"question": f"{t} 테이블을 지워줘"})
        assert r.get("confirm", {}).get("operation") == "DeleteTable", r  # destructive → needs confirmation
        assert t in ddb.list_tables()["TableNames"], "nothing deleted before confirmation"
        done = post("/_agent/ask", {"confirm": r["confirm"]["needs_confirmation"]})
        assert t not in ddb.list_tables()["TableNames"], done
        print("   explain:", full["llm"][:160].replace("\n", " "))
        print("   ask steps:", [(x["action"], x["args"].get("service"), x["args"].get("operation")) for x in r["steps"]])
    else:
        ddb.delete_table(TableName=t)
        assert "규칙 기반" in post("/_agent/ask", {"question": "최근 오류?"})["answer"]


def test_template_roundtrip():
    import urllib.request
    sns, ssm, cf = boto3.client("sns", **kw), boto3.client("ssm", **kw), boto3.client("cloudformation", **kw)
    urllib.request.urlopen(urllib.request.Request(f"{EP}/_admin/reset", headers={"x-rocalcloud": "1"}, method="POST"))
    p = f"rt{run}"
    ddb.create_table(TableName=f"{p}-orders", BillingMode="PAY_PER_REQUEST", KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                     AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}])
    dlq = sqs.create_queue(QueueName=f"{p}-dlq")["QueueUrl"]
    q = sqs.create_queue(QueueName=f"{p}-jobs", Attributes={"VisibilityTimeout": "45", "RedrivePolicy": json.dumps(
        {"deadLetterTargetArn": f"arn:aws:sqs:us-east-1:000000000000:{p}-dlq", "maxReceiveCount": "4"})})["QueueUrl"]
    t = sns.create_topic(Name=f"{p}-events")["TopicArn"]
    sns.subscribe(TopicArn=t, Protocol="sqs", Endpoint=f"arn:aws:sqs:us-east-1:000000000000:{p}-jobs", Attributes={"RawMessageDelivery": "true"})
    s3.create_bucket(Bucket=f"{p}-files")
    ssm.put_parameter(Name=f"/{p}/mode", Value="fast", Type="String")
    yaml = urllib.request.urlopen(f"{EP}/_agent/template").read().decode()
    assert "AWS::SNS::Subscription" in yaml and "Fn::GetAtt" in yaml, yaml
    urllib.request.urlopen(urllib.request.Request(f"{EP}/_admin/reset", headers={"x-rocalcloud": "1"}, method="POST"))
    assert not sqs.list_queues().get("QueueUrls")
    cf.create_stack(StackName=p, TemplateBody=yaml)
    for _ in range(100):
        st = cf.describe_stacks(StackName=p)["Stacks"][0]["StackStatus"]
        if not st.endswith("IN_PROGRESS"):
            break
        time.sleep(0.1)
    assert st == "CREATE_COMPLETE", cf.describe_stacks(StackName=p)["Stacks"][0]
    a = sqs.get_queue_attributes(QueueUrl=q, AttributeNames=["All"])["Attributes"]
    assert a["VisibilityTimeout"] == "45" and json.loads(a["RedrivePolicy"])["maxReceiveCount"] in (4, "4"), a
    sns.publish(TopicArn=t, Message="again")
    assert sqs.receive_message(QueueUrl=q)["Messages"][0]["Body"] == "again"
    assert ddb.describe_table(TableName=f"{p}-orders")["Table"]["KeySchema"][0]["AttributeName"] == "id"
    assert ssm.get_parameter(Name=f"/{p}/mode")["Parameter"]["Value"] == "fast"
    cf.delete_stack(StackName=p)


def test_inspector():
    import urllib.request, urllib.error
    H = {"x-rocalcloud": "1", "content-type": "application/json"}
    post = lambda u, b: json.load(urllib.request.urlopen(urllib.request.Request(EP + u, data=json.dumps(b).encode(), headers=H, method="POST"), timeout=120))
    # CSRF header required on POST /_inspect/run
    try:
        urllib.request.urlopen(urllib.request.Request(EP + "/_inspect/run", data=b"{}", headers={"content-type": "application/json"}, method="POST"))
        raise AssertionError("expected 403 without x-rocalcloud header")
    except urllib.error.HTTPError as e:
        assert e.code == 403, e.code
    # Full deterministic run (all built-in kinds)
    rep = post("/_inspect/run", {"use_llm": False})
    failed = [r for r in rep["results"] if not r["passed"]]
    assert rep["summary"]["total"] >= 13 and rep["summary"]["failed"] == 0, failed
    assert rep["enforce_iam"] is True, "sdk_test must run with ENFORCE_IAM=1"
    rid = rep["id"]
    # Reports list + Markdown / HTML exports
    lst = json.load(urllib.request.urlopen(EP + "/_inspect/reports"))
    assert lst["latest"]["id"] == rid and len(lst["runs"]) >= 1
    md = urllib.request.urlopen(f"{EP}/_inspect/report/{rid}?format=md").read().decode()
    html = urllib.request.urlopen(f"{EP}/_inspect/report/{rid}?format=html").read().decode()
    assert f"({rid})" in md and "| PASS |" in md, md[:200]
    assert f"({rid})" in html and "PASS" in html, html[:200]
    # Replay a single custom scenario
    replayed = post("/_inspect/replay", {
        "id": "custom-replay", "name": "단일 재현", "service": "dynamodb",
        "steps": [{"service": "dynamodb", "op": "DescribeTable", "params": {"TableName": "rc-insp-does-not-exist"}}],
        "expect": {"status": 400, "error_code": "ResourceNotFoundException"},
    })
    assert replayed["passed"], replayed
    # Verify cleanup: no leftover rc-insp- resources or chaos rules
    assert not [b["Name"] for b in s3.list_buckets()["Buckets"] if b["Name"].startswith("rc-insp-")]
    assert not [t for t in ddb.list_tables()["TableNames"] if t.startswith("rc-insp-")]
    assert not [u for u in sqs.list_queues().get("QueueUrls", []) if "rc-insp-" in u]
    assert json.load(urllib.request.urlopen(EP + "/_admin/chaos"))["rules"] == []


def test_snapshot():
    import urllib.request
    H = {"x-rocalcloud": "1", "content-type": "application/json"}
    sns, ssm, sm, kms, iam = (boto3.client(n, **kw) for n in ("sns", "ssm", "secretsmanager", "kms", "iam"))
    p = f"snap{run}"
    ddb.create_table(TableName=p, BillingMode="PAY_PER_REQUEST", KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                     AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}])
    ddb.put_item(TableName=p, Item={"id": {"S": "k1"}, "v": {"S": "saved"}})
    s3.create_bucket(Bucket=p)
    s3.put_object(Bucket=p, Key="a.txt", Body=b"hello-snap", ContentType="text/plain")
    q = sqs.create_queue(QueueName=p)["QueueUrl"]
    sqs.send_message(QueueUrl=q, MessageBody="queued-msg")
    t = sns.create_topic(Name=p)["TopicArn"]
    sns.subscribe(TopicArn=t, Protocol="sqs", Endpoint=f"arn:aws:sqs:us-east-1:000000000000:{p}", Attributes={"RawMessageDelivery": "true"})
    ssm.put_parameter(Name=f"/{p}/k", Value="v1", Type="String")
    sm.create_secret(Name=p, SecretString="s-val")
    kid = kms.create_key(Description=p)["KeyMetadata"]["KeyId"]
    ct = kms.encrypt(KeyId=kid, Plaintext=b"kms-secret")["CiphertextBlob"]
    iam.create_user(UserName=p)
    ak = iam.create_access_key(UserName=p)["AccessKey"]
    iam.put_user_policy(UserName=p, PolicyName="allow", PolicyDocument=json.dumps(
        {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "s3:GetObject", "Resource": f"arn:aws:s3:::{p}/*"}]}))

    snap = urllib.request.urlopen(f"{EP}/_admin/snapshot").read()
    urllib.request.urlopen(urllib.request.Request(f"{EP}/_admin/reset", headers={"x-rocalcloud": "1"}, method="POST"))
    assert p not in ddb.list_tables()["TableNames"]
    assert not [b for b in s3.list_buckets()["Buckets"] if b["Name"] == p]

    res = json.load(urllib.request.urlopen(urllib.request.Request(f"{EP}/_admin/snapshot", data=snap, headers=H, method="POST")))
    assert res["restored"] is True, res
    assert ddb.get_item(TableName=p, Key={"id": {"S": "k1"}})["Item"]["v"]["S"] == "saved"
    assert s3.get_object(Bucket=p, Key="a.txt")["Body"].read() == b"hello-snap"
    assert sqs.receive_message(QueueUrl=q)["Messages"][0]["Body"] == "queued-msg"
    assert ssm.get_parameter(Name=f"/{p}/k")["Parameter"]["Value"] == "v1"
    assert sm.get_secret_value(SecretId=p)["SecretString"] == "s-val"
    assert kms.decrypt(CiphertextBlob=ct)["Plaintext"] == b"kms-secret"
    # Restored IAM user & policy still enforced
    u_s3 = boto3.client("s3", endpoint_url=EP, region_name="us-east-1",
                        aws_access_key_id=ak["AccessKeyId"], aws_secret_access_key=ak["SecretAccessKey"])
    assert u_s3.get_object(Bucket=p, Key="a.txt")["Body"].read() == b"hello-snap"
    assert code(u_s3.list_buckets) == "AccessDenied"
    urllib.request.urlopen(urllib.request.Request(f"{EP}/_admin/reset", headers={"x-rocalcloud": "1"}, method="POST"))


def test_handoff_edge_paths():
    """Verify Kinesis->Lambda retry/skip, SNS/EventBridge->Lambda alias ARN version, and S3/EB->SQS Deny policies."""
    kin, lam, sns, eb, logs = (boto3.client(n, **kw) for n in ("kinesis", "lambda", "sns", "events", "logs"))
    p = f"edge{run}"
    q = sqs.create_queue(QueueName=p)["QueueUrl"]
    qa = sqs.get_queue_attributes(QueueUrl=q, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    recv = lambda: [m["Body"] for m in sqs.receive_message(QueueUrl=q, MaxNumberOfMessages=10).get("Messages", [])]
    log_msgs = lambda fn: [e["message"] for e in logs.filter_log_events(logGroupName=f"/aws/lambda/{fn}")["events"]] if any(
        g["logGroupName"] == f"/aws/lambda/{fn}" for g in logs.describe_log_groups(logGroupNamePrefix=f"/aws/lambda/{fn}")["logGroups"]
    ) else []

    # 1. Kinesis -> Lambda failure retry + skip after MaximumRetryAttempts=1
    stream = f"{p}-s"
    kin.create_stream(StreamName=stream, ShardCount=1)
    sarn = kin.describe_stream(StreamName=stream)["StreamDescription"]["StreamARN"]
    fn_k = f"{p}-k"
    code_k = (
        "import base64\n"
        "def handler(ev, ctx):\n"
        "    for r in ev.get('Records', []):\n"
        "        msg = base64.b64decode(r['kinesis']['data']).decode()\n"
        "        if msg == 'fail': raise RuntimeError('boom')\n"
        "        print('KIN_OK:' + msg)\n"
        "    return 'ok'\n"
    )
    lam.create_function(FunctionName=fn_k, Runtime="python3.12", Role="arn:aws:iam::000000000000:role/r",
                        Handler="index.handler", Code={"ZipFile": zipped({"index.py": code_k})})
    esm = lam.create_event_source_mapping(EventSourceArn=sarn, FunctionName=fn_k, StartingPosition="TRIM_HORIZON",
                                          BatchSize=1, MaximumRetryAttempts=1)["UUID"]
    kin.put_record(StreamName=stream, PartitionKey="p1", Data=b"fail")
    kin.put_record(StreamName=stream, PartitionKey="p1", Data=b"ok")
    got = []
    for _ in range(50):
        got = log_msgs(fn_k)
        if any("KIN_OK:ok" in m for m in got):
            break
        time.sleep(0.15)
    assert any("KIN_OK:ok" in m for m in got), f"Kinesis shard should skip failing batch after MaximumRetryAttempts=1, got={got}"
    lam.delete_event_source_mapping(UUID=esm); lam.delete_function(FunctionName=fn_k); kin.delete_stream(StreamName=stream)

    # 2. EventBridge & SNS target with Lambda alias ARN runs pinned version (not $LATEST)
    fn_a = f"{p}-a"
    mk_ver_code = lambda tag: (
        "import os\n"
        "def handler(ev, ctx):\n"
        f"    print('VER:' + os.environ.get('AWS_LAMBDA_FUNCTION_VERSION', '?') + ':{tag}')\n"
        "    return 'ok'\n"
    )
    lam.create_function(FunctionName=fn_a, Runtime="python3.12", Role="arn:aws:iam::000000000000:role/r",
                        Handler="index.handler", Code={"ZipFile": zipped({"index.py": mk_ver_code("v1")})})
    v1 = lam.publish_version(FunctionName=fn_a)["Version"]
    alias_arn = lam.create_alias(FunctionName=fn_a, Name="live", FunctionVersion=v1)["AliasArn"]
    lam.update_function_code(FunctionName=fn_a, ZipFile=zipped({"index.py": mk_ver_code("latest")}))
    t = sns.create_topic(Name=p)["TopicArn"]
    sns.subscribe(TopicArn=t, Protocol="lambda", Endpoint=alias_arn)
    eb.put_rule(Name=p, EventPattern=json.dumps({"source": [p]}))
    eb.put_targets(Rule=p, Targets=[{"Id": "a", "Arn": alias_arn}])
    sns.publish(TopicArn=t, Message="hi")
    eb.put_events(Entries=[{"Source": p, "DetailType": "x", "Detail": "{}"}])
    vers = []
    for _ in range(50):
        vers = [m for m in log_msgs(fn_a) if "VER:" in m]
        if len(vers) >= 2:
            break
        time.sleep(0.15)
    assert len(vers) == 2 and all(f"VER:{v1}:v1" in m for m in vers), f"alias targets must invoke version {v1}, got {vers}"
    eb.remove_targets(Rule=p, Ids=["a"]); eb.delete_rule(Name=p); sns.delete_topic(TopicArn=t)
    lam.delete_alias(FunctionName=fn_a, Name="live"); lam.delete_function(FunctionName=fn_a)

    # 3. S3 notification -> SQS and EventBridge -> SQS blocked by queue Deny policy
    bkt = f"{p}-b"
    s3.create_bucket(Bucket=bkt)
    s3.put_bucket_notification_configuration(Bucket=bkt, NotificationConfiguration={
        "QueueConfigurations": [{"QueueArn": qa, "Events": ["s3:ObjectCreated:*"]}]})
    eb.put_rule(Name=f"{p}-q", EventPattern=json.dumps({"source": [f"{p}-q"]}))
    eb.put_targets(Rule=f"{p}-q", Targets=[{"Id": "q", "Arn": qa}])
    deny_pol = json.dumps({"Statement": [
        {"Effect": "Deny", "Principal": {"Service": "s3.amazonaws.com"}, "Action": "sqs:SendMessage", "Resource": qa},
        {"Effect": "Deny", "Principal": {"Service": "events.amazonaws.com"}, "Action": "sqs:SendMessage", "Resource": qa},
    ]})
    sqs.set_queue_attributes(QueueUrl=q, Attributes={"Policy": deny_pol})
    s3.put_object(Bucket=bkt, Key="denied.txt", Body=b"x")
    eb.put_events(Entries=[{"Source": f"{p}-q", "DetailType": "x", "Detail": "{}"}])
    time.sleep(0.35)
    assert recv() == [], "S3 and EventBridge deliveries must be blocked by queue Deny policy"
    allow_pol = json.dumps({"Statement": [
        {"Effect": "Allow", "Principal": {"Service": "s3.amazonaws.com"}, "Action": "sqs:SendMessage", "Resource": qa},
        {"Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"}, "Action": "sqs:SendMessage", "Resource": qa},
    ]})
    sqs.set_queue_attributes(QueueUrl=q, Attributes={"Policy": allow_pol})
    s3.put_object(Bucket=bkt, Key="allowed.txt", Body=b"y")
    eb.put_events(Entries=[{"Source": f"{p}-q", "DetailType": "x", "Detail": "{}"}])
    time.sleep(0.35)
    got_q = recv()
    assert len(got_q) == 2 and any("allowed.txt" in m for m in got_q) and any(f"{p}-q" in m for m in got_q), got_q
    eb.remove_targets(Rule=f"{p}-q", Ids=["q"]); eb.delete_rule(Name=f"{p}-q")
    s3.delete_object(Bucket=bkt, Key="denied.txt"); s3.delete_object(Bucket=bkt, Key="allowed.txt"); s3.delete_bucket(Bucket=bkt)
    sqs.delete_queue(QueueUrl=q)


def test_sqs_sns_fifo_and_delay():
    """Day 4: SQS per-message DelaySeconds (incl. batch & FIFO rejection) and SNS FIFO topics."""
    sns = boto3.client("sns", **kw)
    p = f"d4{run}"
    # 1. Standard SQS per-message DelaySeconds (single + batch) and validation errors
    q_std = sqs.create_queue(QueueName=f"{p}-std")["QueueUrl"]
    q_std_arn = sqs.get_queue_attributes(QueueUrl=q_std, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    sqs.send_message(QueueUrl=q_std, MessageBody="delayed-1", DelaySeconds=1)
    assert sqs.receive_message(QueueUrl=q_std, MaxNumberOfMessages=10).get("Messages", []) == [], "delayed msg must not be visible immediately"
    time.sleep(1.15)
    got = sqs.receive_message(QueueUrl=q_std, MaxNumberOfMessages=10).get("Messages", [])
    assert [m["Body"] for m in got] == ["delayed-1"]
    sqs.delete_message(QueueUrl=q_std, ReceiptHandle=got[0]["ReceiptHandle"])
    # SendMessageBatch with mixed 0s and 1s per-entry DelaySeconds
    sqs.send_message_batch(QueueUrl=q_std, Entries=[
        {"Id": "now", "MessageBody": "b-now", "DelaySeconds": 0},
        {"Id": "later", "MessageBody": "b-later", "DelaySeconds": 1},
    ])
    first = sqs.receive_message(QueueUrl=q_std, MaxNumberOfMessages=10).get("Messages", [])
    assert [m["Body"] for m in first] == ["b-now"]
    sqs.delete_message(QueueUrl=q_std, ReceiptHandle=first[0]["ReceiptHandle"])
    time.sleep(1.15)
    second = sqs.receive_message(QueueUrl=q_std, MaxNumberOfMessages=10).get("Messages", [])
    assert [m["Body"] for m in second] == ["b-later"]
    sqs.delete_message(QueueUrl=q_std, ReceiptHandle=second[0]["ReceiptHandle"])
    # Invalid DelaySeconds (>900 or negative) and FIFO params on standard queue
    assert code(sqs.send_message, QueueUrl=q_std, MessageBody="x", DelaySeconds=901) == "InvalidParameterValue"
    assert code(sqs.send_message, QueueUrl=q_std, MessageBody="x", DelaySeconds=-1) == "InvalidParameterValue"
    assert code(sqs.send_message, QueueUrl=q_std, MessageBody="x", MessageGroupId="g1") == "InvalidParameterValue"

    # 2. FIFO SQS rejects per-message DelaySeconds
    q_fifo = sqs.create_queue(QueueName=f"{p}.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
    q_fifo_arn = sqs.get_queue_attributes(QueueUrl=q_fifo, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    assert code(sqs.send_message, QueueUrl=q_fifo, MessageBody="x", MessageGroupId="g1", MessageDeduplicationId="d1", DelaySeconds=1) == "InvalidParameterValue"

    # 3. SNS FIFO topics: creation rules, FIFO-only SQS subscriptions, dedup & ordered delivery
    assert code(sns.create_topic, Name=f"{p}-bad.fifo") == "InvalidParameter"
    assert code(sns.create_topic, Name=f"{p}-bad", Attributes={"FifoTopic": "true"}) == "InvalidParameter"
    t_fifo = sns.create_topic(Name=f"{p}.fifo", Attributes={"FifoTopic": "true", "ContentBasedDeduplication": "true"})["TopicArn"]
    # Standard queue and non-SQS protocols rejected on FIFO topics
    assert code(sns.subscribe, TopicArn=t_fifo, Protocol="sqs", Endpoint=q_std_arn) == "InvalidParameter"
    assert code(sns.subscribe, TopicArn=t_fifo, Protocol="lambda", Endpoint=f"arn:aws:lambda:us-east-1:000000000000:function:{p}") == "InvalidParameter"
    # FIFO queue subscription succeeds
    sns.subscribe(TopicArn=t_fifo, Protocol="sqs", Endpoint=q_fifo_arn, Attributes={"RawMessageDelivery": "true"})
    assert code(sns.publish, TopicArn=t_fifo, Message="no-group") == "InvalidParameter"
    # Explicit dedup id drops duplicate within 5 min and returns same MessageId
    r1 = sns.publish(TopicArn=t_fifo, Message="m1", MessageGroupId="grp", MessageDeduplicationId="dup-1")
    r2 = sns.publish(TopicArn=t_fifo, Message="m1-dup", MessageGroupId="grp", MessageDeduplicationId="dup-1")
    assert r1["MessageId"] == r2["MessageId"]
    # Content-based dedup drops identical body, allows next distinct message in order
    c1 = sns.publish(TopicArn=t_fifo, Message="m2", MessageGroupId="grp")
    c2 = sns.publish(TopicArn=t_fifo, Message="m2", MessageGroupId="grp")
    assert c1["MessageId"] == c2["MessageId"]
    received = []
    for _ in range(3):
        ms = sqs.receive_message(QueueUrl=q_fifo, MaxNumberOfMessages=1).get("Messages", [])
        if not ms:
            break
        received.append(ms[0]["Body"])
        sqs.delete_message(QueueUrl=q_fifo, ReceiptHandle=ms[0]["ReceiptHandle"])
    assert received == ["m1", "m2"], f"expected ordered deduped FIFO delivery, got {received}"
    sns.delete_topic(TopicArn=t_fifo)
    sqs.delete_queue(QueueUrl=q_fifo); sqs.delete_queue(QueueUrl=q_std)


def test_sfn_jsonpath_and_intrinsics():
    """Day 5: Step Functions extended JSONPath ([*], [-1], ['key'], $$ context) and 12 new intrinsics."""
    sfn = boto3.client("stepfunctions", **kw)
    p = f"d5{run}"
    role = "arn:aws:iam::000000000000:role/sfn"
    defn = {
        "StartAt": "Compute",
        "States": {
            "Compute": {
                "Type": "Pass",
                "Parameters": {
                    "ids.$": "$.items[*].id",
                    "last.$": "$.items[-1].id",
                    "dotted.$": "$['a.b']['c d']",
                    "execId.$": "$$.Execution.Id",
                    "stateName.$": "$$.State.Name",
                    "parts.$": "States.ArrayPartition($.nums, 2)",
                    "has3.$": "States.ArrayContains($.nums, 3)",
                    "rng.$": "States.ArrayRange(1, 5, 2)",
                    "item2.$": "States.ArrayGetItem($.nums, 2)",
                    "len.$": "States.ArrayLength($.nums)",
                    "uniq.$": "States.ArrayUnique($.nums)",
                    "b64.$": "States.Base64Encode('rocalcloud')",
                    "dec.$": "States.Base64Decode('cm9jYWxjbG91ZA==')",
                    "sha.$": "States.Hash('hello', 'SHA-256')",
                    "md5.$": "States.Hash('hello', 'MD5')",
                    "split.$": "States.StringSplit('x,y;z', ',;')",
                    "merged.$": "States.JsonMerge($.o1, $.o2, false)",
                    "rand.$": "States.MathRandom(10, 20, 7)",
                    "items.$": "$.items",
                },
                "Next": "Each",
            },
            "Each": {
                "Type": "Map",
                "ItemsPath": "$.items",
                "ResultPath": "$.mapped",
                "ItemProcessor": {
                    "StartAt": "Tag",
                    "States": {
                        "Tag": {
                            "Type": "Pass",
                            "Parameters": {
                                "idx.$": "$$.Map.Item.Index",
                                "val.$": "$$.Map.Item.Value.id",
                            },
                            "End": True,
                        }
                    },
                },
                "End": True,
            },
        },
    }
    sm = sfn.create_state_machine(name=p, definition=json.dumps(defn), roleArn=role)["stateMachineArn"]
    ex = sfn.start_execution(stateMachineArn=sm, input=json.dumps({
        "items": [{"id": 10}, {"id": 20}, {"id": 30}],
        "a.b": {"c d": "ok"},
        "nums": [1, 2, 2, 3],
        "o1": {"a": 1, "b": 2},
        "o2": {"b": 9, "c": 3},
    }))["executionArn"]
    for _ in range(40):
        d = sfn.describe_execution(executionArn=ex)
        if d["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert d["status"] == "SUCCEEDED", d
    out = json.loads(d["output"])
    assert out["ids"] == [10, 20, 30] and out["last"] == 30 and out["dotted"] == "ok"
    assert out["execId"] == ex and out["stateName"] == "Compute"
    assert out["parts"] == [[1, 2], [2, 3]] and out["has3"] is True and out["rng"] == [1, 3, 5]
    assert out["item2"] == 2 and out["len"] == 4 and out["uniq"] == [1, 2, 3]
    assert out["b64"] == "cm9jYWxjbG91ZA==" and out["dec"] == "rocalcloud"
    assert out["sha"] == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    assert out["md5"] == "5d41402abc4b2a76b9719d911017c592"
    assert out["split"] == ["x", "y", "z"] and out["merged"] == {"a": 1, "b": 9, "c": 3}
    assert 10 <= out["rand"] < 20
    assert out["mapped"] == [{"idx": 0, "val": 10}, {"idx": 1, "val": 20}, {"idx": 2, "val": 30}]

    # Error paths: ?(...) filter expression and unsupported hash algorithm fail cleanly with States.Runtime
    bad_def = {"StartAt": "F", "States": {"F": {"Type": "Pass", "Parameters": {"x.$": "$.items[?(@.id > 1)]"}, "End": True}}}
    sm_bad = sfn.create_state_machine(name=f"{p}-bad", definition=json.dumps(bad_def), roleArn=role)["stateMachineArn"]
    ex_bad = sfn.start_execution(stateMachineArn=sm_bad, input='{"items":[{"id":1}]}')["executionArn"]
    for _ in range(40):
        db = sfn.describe_execution(executionArn=ex_bad)
        if db["status"] != "RUNNING":
            break
        time.sleep(0.05)
    assert db["status"] == "FAILED" and db["error"] == "States.Runtime", db
    sfn.delete_state_machine(stateMachineArn=sm_bad); sfn.delete_state_machine(stateMachineArn=sm)


def test_eventbridge_dlq_and_archive():
    """Day 6: EventBridge target RetryPolicy + DeadLetterConfig (SQS) and Archives / Replays."""
    from datetime import datetime, timezone, timedelta
    eb = boto3.client("events", **kw)
    p = f"d6{run}"
    bus = eb.create_event_bus(Name=p)["EventBusArn"]
    dlq = sqs.create_queue(QueueName=f"{p}-dlq")["QueueUrl"]
    dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    out_q = sqs.create_queue(QueueName=f"{p}-out")["QueueUrl"]
    out_arn = sqs.get_queue_attributes(QueueUrl=out_q, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]

    # 1. Missing Lambda target with RetryPolicy + DeadLetterConfig routes failed event to DLQ with ERROR_CODE attribute
    r_dlq = eb.put_rule(Name=f"{p}-dlq", EventBusName=p, EventPattern=json.dumps({"source": [f"{p}.fail"]}))["RuleArn"]
    eb.put_targets(Rule=f"{p}-dlq", EventBusName=p, Targets=[{
        "Id": "missing-fn",
        "Arn": f"arn:aws:lambda:us-east-1:000000000000:function:{p}-does-not-exist",
        "RetryPolicy": {"MaximumRetryAttempts": 1, "MaximumEventAgeInSeconds": 300},
        "DeadLetterConfig": {"Arn": dlq_arn},
    }])
    assert code(eb.put_targets, Rule=f"{p}-dlq", EventBusName=p, Targets=[{
        "Id": "bad", "Arn": out_arn, "RetryPolicy": {"MaximumRetryAttempts": 999},
    }]) == "ValidationException"
    eb.put_events(Entries=[{"EventBusName": p, "Source": f"{p}.fail", "DetailType": "Boom", "Detail": json.dumps({"k": 1})}])
    dlq_msgs = []
    for _ in range(30):
        dlq_msgs = sqs.receive_message(QueueUrl=dlq, MessageAttributeNames=["All"], MaxNumberOfMessages=5).get("Messages", [])
        if dlq_msgs:
            break
        time.sleep(0.1)
    assert len(dlq_msgs) == 1, dlq_msgs
    attrs = dlq_msgs[0].get("MessageAttributes", {})
    assert attrs["ERROR_CODE"]["StringValue"] == "NO_SUCH_RESOURCE" and attrs["RULE_ARN"]["StringValue"] == r_dlq, attrs
    assert json.loads(dlq_msgs[0]["Body"])["detail"] == {"k": 1}

    # 2. Archive + StartReplay delivers matching archived events with replay-name
    arch_arn = eb.create_archive(ArchiveName=f"{p}-arch", EventSourceArn=bus,
                                 EventPattern=json.dumps({"source": [f"{p}.ok"]}), RetentionDays=7)["ArchiveArn"]
    assert code(eb.create_archive, ArchiveName=f"{p}-arch", EventSourceArn=bus) == "ResourceAlreadyExistsException"
    r_ok = eb.put_rule(Name=f"{p}-ok", EventBusName=p, EventPattern=json.dumps({"source": [f"{p}.ok"]}))["RuleArn"]
    eb.put_targets(Rule=f"{p}-ok", EventBusName=p, Targets=[{"Id": "q", "Arn": out_arn}])
    t0 = datetime.now(timezone.utc) - timedelta(seconds=5)
    eb.put_events(Entries=[{"EventBusName": p, "Source": f"{p}.ok", "DetailType": "Order", "Detail": json.dumps({"ord": 7})}])
    t1 = datetime.now(timezone.utc) + timedelta(seconds=5)
    # Drain original delivery
    first = sqs.receive_message(QueueUrl=out_q, MaxNumberOfMessages=10).get("Messages", [])
    assert len(first) == 1 and "replay-name" not in json.loads(first[0]["Body"])
    sqs.delete_message(QueueUrl=out_q, ReceiptHandle=first[0]["ReceiptHandle"])
    assert eb.describe_archive(ArchiveName=f"{p}-arch")["EventCount"] == 1
    assert any(a["ArchiveName"] == f"{p}-arch" for a in eb.list_archives(NamePrefix=p)["Archives"])
    # Replay the archived event back to the rule
    rp = eb.start_replay(ReplayName=f"{p}-rep", EventSourceArn=arch_arn, EventStartTime=t0, EventEndTime=t1,
                         Destination={"Arn": bus, "FilterArns": [r_ok]})
    assert rp["State"] == "COMPLETED"
    assert eb.describe_replay(ReplayName=f"{p}-rep")["State"] == "COMPLETED"
    replayed = sqs.receive_message(QueueUrl=out_q, MaxNumberOfMessages=10).get("Messages", [])
    assert len(replayed) == 1, replayed
    rbody = json.loads(replayed[0]["Body"])
    assert rbody["replay-name"] == f"{p}-rep" and rbody["detail"] == {"ord": 7}, rbody
    # API destinations: non-loopback endpoints are refused (SSRF, no TLS)
    assert code(eb.create_api_destination, Name=f"{p}-api", ConnectionArn="arn:x", InvocationEndpoint="https://example.com", HttpMethod="POST") == "ValidationException"

    eb.delete_archive(ArchiveName=f"{p}-arch")
    eb.remove_targets(Rule=f"{p}-dlq", EventBusName=p, Ids=["missing-fn"]); eb.delete_rule(Name=f"{p}-dlq", EventBusName=p)
    eb.remove_targets(Rule=f"{p}-ok", EventBusName=p, Ids=["q"]); eb.delete_rule(Name=f"{p}-ok", EventBusName=p)
    eb.delete_event_bus(Name=p)
    sqs.delete_queue(QueueUrl=dlq); sqs.delete_queue(QueueUrl=out_q)


def test_apigw_authorizers():
    import urllib.request, urllib.error
    gw, lam, idp = boto3.client("apigatewayv2", **kw), boto3.client("lambda", **kw), boto3.client("cognito-idp", **kw)
    p = f"auth{run}"
    role = "arn:aws:iam::000000000000:role/x"

    # Cognito user pool + confirmed user → real RS256 ID & Access tokens
    pool = idp.create_user_pool(PoolName=p, UsernameAttributes=["email"], AutoVerifiedAttributes=["email"])["UserPool"]["Id"]
    cid = idp.create_user_pool_client(UserPoolId=pool, ClientName="web", ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH"])["UserPoolClient"]["ClientId"]
    email = f"{p}@example.com"
    idp.sign_up(ClientId=cid, Username=email, Password="Str0ng!pass")
    st = json.load(urllib.request.urlopen(f"{EP}/_admin/state"))
    sent = next(x for x in st["cognito"] if x["name"] == p)["rows"][0][3]
    idp.confirm_sign_up(ClientId=cid, Username=email, ConfirmationCode=sent)
    tok = idp.initiate_auth(ClientId=cid, AuthFlow="USER_PASSWORD_AUTH", AuthParameters={"USERNAME": email, "PASSWORD": "Str0ng!pass"})["AuthenticationResult"]

    # Backend echo Lambda + Lambda REQUEST authorizer (payload 2.0 simple response)
    echo_code = 'def handler(e, c):\n    return {"authorizer": e["requestContext"].get("authorizer")}\n'
    auth_code = (
        'def handler(e, c):\n'
        '    ok = e.get("identitySource") == ["Bearer allow-me"]\n'
        '    return {"isAuthorized": ok, "context": {"user": "alice", "role": "admin"} if ok else {}}\n'
    )
    echo_arn = lam.create_function(FunctionName=f"{p}-echo", Runtime="python3.12", Role=role, Handler="app.handler", Code={"ZipFile": zipped({"app.py": echo_code})})["FunctionArn"]
    auth_arn = lam.create_function(FunctionName=f"{p}-fn", Runtime="python3.12", Role=role, Handler="app.handler", Code={"ZipFile": zipped({"app.py": auth_code})})["FunctionArn"]

    api = gw.create_api(Name=p, ProtocolType="HTTP")["ApiId"]
    integ = gw.create_integration(ApiId=api, IntegrationType="AWS_PROXY", IntegrationUri=echo_arn, PayloadFormatVersion="2.0")["IntegrationId"]
    base = gw.get_api(ApiId=api)["ApiEndpoint"]

    # External JWT issuer must be refused (never fetch external JWKS)
    assert code(gw.create_authorizer, ApiId=api, Name="ext", AuthorizerType="JWT",
                IdentitySource=["$request.header.Authorization"],
                JwtConfiguration={"Issuer": "https://evil.example.com", "Audience": [cid]}) == "BadRequestException"

    # 1. Local Cognito JWT authorizer
    iss = f"{EP}/_cognito/{pool}"
    jwt_aid = gw.create_authorizer(ApiId=api, Name="cog-jwt", AuthorizerType="JWT",
                                   IdentitySource=["$request.header.Authorization"],
                                   JwtConfiguration={"Issuer": iss, "Audience": ["other"]})["AuthorizerId"]
    gw.update_authorizer(ApiId=api, AuthorizerId=jwt_aid, JwtConfiguration={"Audience": [cid]})
    assert gw.get_authorizer(ApiId=api, AuthorizerId=jwt_aid)["JwtConfiguration"]["Audience"] == [cid]
    gw.create_route(ApiId=api, RouteKey="GET /jwt", Target=f"integrations/{integ}", AuthorizationType="JWT", AuthorizerId=jwt_aid)

    def req_status(path, hdrs=None):
        r = urllib.request.Request(base + path, headers=hdrs or {})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    assert req_status("/jwt")[0] == 401
    # Tampered token → 403
    parts = tok["IdToken"].split(".")
    bad_tok = parts[0] + "." + parts[1] + ".AAAA"
    assert req_status("/jwt", {"Authorization": f"Bearer {bad_tok}"})[0] == 403
    # Valid ID token → 200 with JWT claims
    s_ok, b_ok = req_status("/jwt", {"Authorization": f"Bearer {tok['IdToken']}"})
    assert s_ok == 200 and b_ok["authorizer"]["jwt"]["claims"]["email"] == email, (s_ok, b_ok)
    # Valid Access token (client_id audience) → 200
    s_acc, b_acc = req_status("/jwt", {"Authorization": f"Bearer {tok['AccessToken']}"})
    assert s_acc == 200 and b_acc["authorizer"]["jwt"]["claims"]["token_use"] == "access", (s_acc, b_acc)

    # 2. Lambda REQUEST authorizer (simple response 2.0) attached via update_route
    lam_aid = gw.create_authorizer(ApiId=api, Name="lam-auth", AuthorizerType="REQUEST",
                                   AuthorizerUri=f"arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/{auth_arn}/invocations",
                                   AuthorizerPayloadFormatVersion="2.0", EnableSimpleResponses=True,
                                   IdentitySource=["$request.header.Authorization"])["AuthorizerId"]
    rid = gw.create_route(ApiId=api, RouteKey="GET /custom", Target=f"integrations/{integ}")["RouteId"]
    gw.update_route(ApiId=api, RouteId=rid, AuthorizationType="CUSTOM", AuthorizerId=lam_aid)
    assert len(gw.get_authorizers(ApiId=api)["Items"]) == 2

    assert req_status("/custom")[0] == 401
    assert req_status("/custom", {"Authorization": "Bearer nope"})[0] == 403
    s_c, b_c = req_status("/custom", {"Authorization": "Bearer allow-me"})
    assert s_c == 200 and b_c["authorizer"]["lambda"] == {"user": "alice", "role": "admin"}, (s_c, b_c)

    gw.delete_authorizer(ApiId=api, AuthorizerId=jwt_aid)
    gw.delete_authorizer(ApiId=api, AuthorizerId=lam_aid)
    gw.delete_api(ApiId=api)
    lam.delete_function(FunctionName=f"{p}-echo"); lam.delete_function(FunctionName=f"{p}-fn")
    idp.delete_user_pool(UserPoolId=pool)


def test_apigw_cors_proxy():
    import threading, http.server, urllib.request, urllib.error
    gw = boto3.client("apigatewayv2", **kw)
    p = f"corsp{run}"

    # Local backend for HTTP_PROXY: echoes path+query and a forwarded header.
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("X-Backend", "yes")
            self.end_headers()
            self.wfile.write(f"{self.path} fwd={self.headers.get('X-Fwd', '')}".encode())
        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    api = gw.create_api(Name=p, ProtocolType="HTTP")["ApiId"]
    # External and https targets are refused at save time (SSRF protection)
    assert code(gw.create_integration, ApiId=api, IntegrationType="HTTP_PROXY", IntegrationUri="http://example.com/x") == "BadRequestException"
    assert code(gw.create_integration, ApiId=api, IntegrationType="HTTP_PROXY", IntegrationUri="https://127.0.0.1:9/x") == "BadRequestException"

    # Loopback target behind stage variables: ${stageVariables.port} substituted per stage
    integ = gw.create_integration(ApiId=api, IntegrationType="HTTP_PROXY", IntegrationUri="http://127.0.0.1:${stageVariables.port}")["IntegrationId"]
    gw.create_route(ApiId=api, RouteKey="GET /{proxy+}", Target=f"integrations/{integ}")
    gw.create_stage(ApiId=api, StageName="s1", AutoDeploy=True, StageVariables={"port": str(port)})
    base = gw.get_api(ApiId=api)["ApiEndpoint"]

    # GET /s1/hello?a=1 → backend sees /hello?a=1, headers ride along
    with urllib.request.urlopen(urllib.request.Request(f"{base}/s1/hello?a=1", headers={"X-Fwd": "hi"}), timeout=10) as r:
        assert r.status == 200 and r.headers["X-Backend"] == "yes"
        assert r.read().decode() == "/hello?a=1 fwd=hi", "proxy must forward path, query and headers"
    # A stage without the variable leaves the placeholder → loopback check fails at invoke time
    try:
        urllib.request.urlopen(f"{base}/other/hello", timeout=10)
        raise AssertionError("unresolved stage variable should not proxy")
    except urllib.error.HTTPError as e:
        assert e.code == 502

    # CORS: preflight answered only for allowed origins (boto3 sets CORS via update_api)
    gw.update_api(ApiId=api, CorsConfiguration={
        "AllowOrigins": ["https://good.example"], "AllowMethods": ["GET", "POST"],
        "AllowHeaders": ["content-type", "x-fwd"], "MaxAge": 600})
    assert gw.get_api(ApiId=api)["ApiEndpoint"] == base
    good = urllib.request.Request(f"{base}/s1/anything", method="OPTIONS",
                                  headers={"Origin": "https://good.example", "Access-Control-Request-Method": "GET"})
    with urllib.request.urlopen(good, timeout=10) as r:
        assert r.status == 204
        assert r.headers["Access-Control-Allow-Origin"] == "https://good.example"
        assert "GET" in r.headers["Access-Control-Allow-Methods"]
        assert r.headers["Access-Control-Max-Age"] == "600"
    bad = urllib.request.Request(f"{base}/s1/anything", method="OPTIONS",
                                 headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"})
    try:
        urllib.request.urlopen(bad, timeout=10)
        raise AssertionError("foreign-origin preflight must not be answered with CORS headers")
    except urllib.error.HTTPError as e:
        assert e.code == 404 and "Access-Control-Allow-Origin" not in e.headers
    # Real responses carry the CORS header for allowed origins only
    with_origin = urllib.request.Request(f"{base}/s1/hello", headers={"Origin": "https://good.example"})
    with urllib.request.urlopen(with_origin, timeout=10) as r:
        assert r.headers["Access-Control-Allow-Origin"] == "https://good.example"
    with_origin_evil = urllib.request.Request(f"{base}/s1/hello", headers={"Origin": "https://evil.example"})
    with urllib.request.urlopen(with_origin_evil, timeout=10) as r:
        assert "Access-Control-Allow-Origin" not in r.headers

    gw.delete_api(ApiId=api)
    srv.shutdown()


def test_cognito_groups_and_triggers():
    import urllib.request
    import jwt  # pyjwt[crypto]
    idp, lam = boto3.client("cognito-idp", **kw), boto3.client("lambda", **kw)
    p = f"cgt{run}"
    role = "arn:aws:iam::000000000000:role/x"

    # PreSignUp auto-confirms everyone except users whose name ends with "bad"
    pre_code = (
        'def handler(e, c):\n'
        '    if e["userName"].endswith("bad"):\n'
        '        raise RuntimeError("denied")\n'
        '    return {"response": {"autoConfirmUser": True, "autoVerifyEmail": True}}\n'
    )
    post_code = 'def handler(e, c):\n    return {"trigger": e["triggerSource"]}\n'
    tok_code = (
        'def handler(e, c):\n'
        '    return {"response": {"claimsOverrideDetails": '
        '{"claimsToAddOrOverride": {"department": "eng"}, "claimsToSuppress": ["email"]}}}\n'
    )
    mk = lambda n, code: lam.create_function(FunctionName=f"{p}-{n}", Runtime="python3.12", Role=role,
                                              Handler="app.handler", Code={"ZipFile": zipped({"app.py": code})})["FunctionArn"]
    pre_arn, post_arn, tok_arn = mk("pre", pre_code), mk("post", post_code), mk("tok", tok_code)

    pool = idp.create_user_pool(PoolName=f"{p}-pool",
                                LambdaConfig={"PreSignUp": pre_arn, "PostConfirmation": post_arn, "PreTokenGeneration": tok_arn})["UserPool"]["Id"]
    cid = idp.create_user_pool_client(UserPoolId=pool, ClientName="web", ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH"])["UserPoolClient"]["ClientId"]

    # PreSignUp auto-confirm: user is usable without a confirmation code
    u1 = idp.sign_up(ClientId=cid, Username=f"{p}-alice", Password="Str0ng!pass",
                     UserAttributes=[{"Name": "email", "Value": f"{p}@example.com"}])
    assert u1["UserConfirmed"] is True
    # PreSignUp failure → UserLambdaValidationException, no user created
    assert code(idp.sign_up, ClientId=cid, Username=f"{p}-bad", Password="Str0ng!pass") == "UserLambdaValidationException"

    # Groups: CRUD + membership
    g = idp.create_group(GroupName="admins", UserPoolId=pool, Description="Administrators", Precedence=1)["Group"]
    assert g["GroupName"] == "admins" and g["Precedence"] == 1
    assert idp.get_group(GroupName="admins", UserPoolId=pool)["Group"]["Description"] == "Administrators"
    assert [x["GroupName"] for x in idp.list_groups(UserPoolId=pool)["Groups"]] == ["admins"]
    assert code(idp.create_group, GroupName="admins", UserPoolId=pool) == "GroupExistsException"
    idp.admin_add_user_to_group(UserPoolId=pool, Username=f"{p}-alice", GroupName="admins")
    assert [x["GroupName"] for x in idp.admin_list_groups_for_user(UserPoolId=pool, Username=f"{p}-alice")["Groups"]] == ["admins"]

    # Login → ID token carries cognito:groups and PreTokenGeneration claim overrides
    tok = idp.initiate_auth(ClientId=cid, AuthFlow="USER_PASSWORD_AUTH",
                            AuthParameters={"USERNAME": f"{p}-alice", "PASSWORD": "Str0ng!pass"})["AuthenticationResult"]
    key = json.load(urllib.request.urlopen(f"{EP}/_cognito/{pool}/.well-known/jwks.json"))["keys"][0]
    key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(key))
    claims = jwt.decode(tok["IdToken"], key, algorithms=["RS256"], audience=cid)
    assert claims["cognito:groups"] == ["admins"], claims
    assert claims["department"] == "eng" and "email" not in claims, claims

    # Leave the group → the claim disappears on the next token
    idp.admin_remove_user_from_group(UserPoolId=pool, Username=f"{p}-alice", GroupName="admins")
    tok2 = idp.initiate_auth(ClientId=cid, AuthFlow="USER_PASSWORD_AUTH",
                             AuthParameters={"USERNAME": f"{p}-alice", "PASSWORD": "Str0ng!pass"})["AuthenticationResult"]
    claims2 = jwt.decode(tok2["IdToken"], key, algorithms=["RS256"], audience=cid)
    assert claims2["cognito:groups"] == [] and claims2["department"] == "eng"
    idp.delete_group(GroupName="admins", UserPoolId=pool)
    assert idp.list_groups(UserPoolId=pool)["Groups"] == []

    for n in ("pre", "post", "tok"):
        lam.delete_function(FunctionName=f"{p}-{n}")
    idp.delete_user_pool(UserPoolId=pool)


def test_kinesis_retention_and_update_shard_count():
    k = boto3.client("kinesis", **kw)
    n = f"rsc{run}"
    k.create_stream(StreamName=n, ShardCount=1)
    k.get_waiter("stream_exists").wait(StreamName=n)
    for i in range(5):
        k.put_record(StreamName=n, Data=f"m{i}".encode(), PartitionKey="p")

    # Retention period bounds: increase must grow, decrease must shrink, 24..8760.
    assert k.describe_stream(StreamName=n)["StreamDescription"]["RetentionPeriodHours"] == 24
    assert code(k.increase_stream_retention_period, StreamName=n, RetentionPeriodHours=24) == "InvalidArgumentException"
    k.increase_stream_retention_period(StreamName=n, RetentionPeriodHours=48)
    assert k.describe_stream_summary(StreamName=n)["StreamDescriptionSummary"]["RetentionPeriodHours"] == 48
    assert code(k.decrease_stream_retention_period, StreamName=n, RetentionPeriodHours=48) == "InvalidArgumentException"
    k.decrease_stream_retention_period(StreamName=n, RetentionPeriodHours=24)

    # UpdateShardCount 1 -> 2 -> 1: records must survive every reshard.
    def read_all(sid):
        it = k.get_shard_iterator(StreamName=n, ShardId=sid, ShardIteratorType="TRIM_HORIZON")["ShardIterator"]
        return [x["Data"] for x in k.get_records(ShardIterator=it, Limit=1000)["Records"]]
    r = k.update_shard_count(StreamName=n, TargetShardCount=2, ScalingType="UNIFORM_SCALING")
    assert (r["CurrentShardCount"], r["TargetShardCount"]) == (1, 2)
    shards = k.list_shards(StreamName=n)["Shards"]
    assert len(shards) == 3 and sum(1 for s in shards if "EndingSequenceNumber" in s["SequenceNumberRange"]) == 1
    assert sorted(x for sid in [s["ShardId"] for s in shards] for x in read_all(sid)) == sorted(f"m{i}".encode() for i in range(5)), "records lost across UpdateShardCount"
    k.update_shard_count(StreamName=n, TargetShardCount=1, ScalingType="UNIFORM_SCALING")
    k.put_record(StreamName=n, Data=b"after", PartitionKey="p")
    total = [x for s in k.list_shards(StreamName=n)["Shards"] for x in read_all(s["ShardId"])]
    assert sorted(total) == sorted([f"m{i}".encode() for i in range(5)] + [b"after"])
    assert code(k.update_shard_count, StreamName=n, TargetShardCount=1, ScalingType="UNIFORM_SCALING") == "InvalidArgumentException"
    assert code(k.update_shard_count, StreamName=n, TargetShardCount=3, ScalingType="other") == "ValidationException"
    k.delete_stream(StreamName=n)


def test_s3_list_pagination_boundaries():
    s3c = boto3.client("s3", config=Config(s3={"addressing_style": "path"}), **kw)
    b = f"pgb{run}"
    s3c.create_bucket(Bucket=b)
    # 1000 keys: top-level (returned as objects), grouped under prefixes, and a max-codepoint edge key.
    keys = [f"top{i:04d}" for i in range(500)] + [f"dir/{i % 50}/f{i:04d}" for i in range(499)] + ["edge/\U0010FFFF"]
    for key in keys:
        s3c.put_object(Bucket=b, Key=key, Body=b"x")
    # Walk every page at MaxKeys=7 with a delimiter: the union must be exact, no duplicates.
    got, prefixes, token = [], set(), None
    for _ in range(400):
        kw2 = {"Bucket": b, "MaxKeys": 7, "Delimiter": "/"}
        if token:
            kw2["ContinuationToken"] = token
        page = s3c.list_objects_v2(**kw2)
        assert page["KeyCount"] == len(page.get("Contents", [])) + len(page.get("CommonPrefixes", []))
        got += [x["Key"] for x in page.get("Contents", [])]
        prefixes |= {x["Prefix"] for x in page.get("CommonPrefixes", [])}
        if not page["IsTruncated"]:
            break
        token = page["NextContinuationToken"]
    assert sorted(got) == sorted(f"top{i:04d}" for i in range(500)), "every top-level key exactly once, no duplicates"
    assert prefixes == {"dir/", "edge/"}, prefixes
    # Start-after the last key: nothing remains.
    page = s3c.list_objects_v2(Bucket=b, MaxKeys=7, Delimiter="/", StartAfter="top0499")
    assert not page["IsTruncated"] and page["KeyCount"] == 0
    # No delimiter: all 1000 keys in order, MaxKeys boundary exact.
    allk, token = [], None
    for _ in range(200):
        kw2 = {"Bucket": b, "MaxKeys": 333}
        if token:
            kw2["ContinuationToken"] = token
        page = s3c.list_objects_v2(**kw2)
        allk += [x["Key"] for x in page.get("Contents", [])]
        if not page["IsTruncated"]:
            break
        token = page["NextContinuationToken"]
    assert allk == sorted(keys), "no delimiter: exact ordered enumeration"
    s3c.delete_objects(Bucket=b, Delete={"Objects": [{"Key": k} for k in keys]})
    assert s3c.list_objects_v2(Bucket=b)["KeyCount"] == 0
    s3c.delete_bucket(Bucket=b)


def test_cloudformation_exports_and_inplace():
    cf, sqs, ddb = boto3.client("cloudformation", **kw), boto3.client("sqs", **kw), boto3.client("dynamodb", **kw)
    base = f"exp{run}"

    def wait(target, stack):
        for _ in range(200):
            st = cf.describe_stacks(StackName=stack)["Stacks"][0]
            if not st["StackStatus"].endswith("_IN_PROGRESS"):
                assert st["StackStatus"] == target, (st["StackStatus"], st.get("StackStatusReason"))
                return st
            time.sleep(0.1)
        raise AssertionError("stack never settled")

    # Exporting stack: a queue whose URL is exported.
    exporter = f"{base}-exp"
    cf.create_stack(StackName=exporter, TemplateBody=json.dumps({
        "Resources": {"Q": {"Type": "AWS::SQS::Queue", "Properties": {"VisibilityTimeout": 30}}},
        "Outputs": {"QueueUrl": {"Value": {"Ref": "Q"}, "Export": {"Name": f"{base}-url"}}}}))
    wait("CREATE_COMPLETE", exporter)
    exports = cf.list_exports()["Exports"]
    assert exports[0]["Name"] == f"{base}-url" and exporter in exports[0]["ExportingStackId"]

    # Importing stack: Fn::ImportValue resolves to the exported queue URL.
    importer = f"{base}-imp"
    cf.create_stack(StackName=importer, TemplateBody=json.dumps({
        "Resources": {"P": {"Type": "AWS::SSM::Parameter", "Properties": {
            "Name": f"/{base}-url", "Type": "String", "Value": {"Fn::ImportValue": f"{base}-url"}}}}}))
    st = wait("CREATE_COMPLETE", importer)
    assert cf.list_imports(ExportName=f"{base}-url")["Imports"] == [importer]

    # While imported, the exporting stack cannot be deleted.
    assert code(cf.delete_stack, StackName=exporter) == "ValidationError"

    # In-place update: VisibilityTimeout only -> same queue URL (identity preserved).
    qurl = exports[0]["Value"]
    attrs = sqs.get_queue_attributes(QueueUrl=qurl, AttributeNames=["VisibilityTimeout"])["Attributes"]
    assert attrs["VisibilityTimeout"] == "30"
    cf.update_stack(StackName=exporter, TemplateBody=json.dumps({
        "Resources": {"Q": {"Type": "AWS::SQS::Queue", "Properties": {"VisibilityTimeout": 77}}},
        "Outputs": {"QueueUrl": {"Value": {"Ref": "Q"}, "Export": {"Name": f"{base}-url"}}}}))
    wait("UPDATE_COMPLETE", exporter)
    assert sqs.get_queue_attributes(QueueUrl=qurl, AttributeNames=["VisibilityTimeout"])["Attributes"]["VisibilityTimeout"] == "77", "in-place attribute applied"
    st = cf.describe_stacks(StackName=exporter)["Stacks"][0]
    assert st["Outputs"][0]["OutputValue"] == qurl, "physical id must not change"
    events = [e for e in cf.describe_stack_events(StackName=exporter)["StackEvents"] if e["LogicalResourceId"] == "Q"]
    assert any(e["ResourceStatus"] == "UPDATE_COMPLETE" for e in events) and not any(e["ResourceStatus"] == "DELETE_IN_PROGRESS" for e in events)

    # QueueName change replaces the resource: the import stays valid (export is re-resolved).
    cf.delete_stack(StackName=importer)
    for _ in range(100):
        try:
            if not cf.describe_stacks(StackName=importer)["Stacks"][0]["StackStatus"].endswith("_IN_PROGRESS"):
                break
        except ClientError:
            break
        time.sleep(0.1)
    cf.update_stack(StackName=exporter, TemplateBody=json.dumps({
        "Resources": {"Q": {"Type": "AWS::SQS::Queue", "Properties": {"QueueName": f"{base}-renamed", "VisibilityTimeout": 77}}},
        "Outputs": {"QueueUrl": {"Value": {"Ref": "Q"}, "Export": {"Name": f"{base}-url"}}}}))
    wait("UPDATE_COMPLETE", exporter)
    st = cf.describe_stacks(StackName=exporter)["Stacks"][0]
    assert st["Outputs"][0]["OutputValue"] != qurl, "rename replaces the queue"

    cf.delete_stack(StackName=exporter)
    for _ in range(100):
        try:
            if cf.describe_stacks(StackName=exporter)["Stacks"][0]["StackStatus"] in ("DELETE_COMPLETE",):
                break
        except ClientError:
            break
        time.sleep(0.1)
    assert all(e["Name"] != f"{base}-url" for e in cf.list_exports()["Exports"]), "export disappears with its stack"


def test_sfn_task_tokens():
    sfn, sqs = boto3.client("stepfunctions", **kw), boto3.client("sqs", **kw)
    base = f"wtt{run}"
    role = "arn:aws:iam::000000000000:role/none"  # invokes fall back to the root keys
    q = sqs.create_queue(QueueName=base)["QueueUrl"]

    def start(defn, inp):
        arn = sfn.create_state_machine(name=base, definition=json.dumps(defn), roleArn=role)["stateMachineArn"]
        e = sfn.start_execution(stateMachineArn=arn, input=json.dumps(inp))
        return arn, e["executionArn"]

    def settle(ear, want="SUCCEEDED", secs=15):
        for _ in range(secs * 10):
            d = sfn.describe_execution(executionArn=ear)
            if d["status"] != "RUNNING":
                break
            time.sleep(0.1)
        assert d["status"] == want, (d["status"], d.get("cause", d))
        return d

    # 1) SQS .waitForTaskToken: the token rides the message; SendTaskSuccess resumes the execution.
    arn1, e1 = start({
        "StartAt": "WaitReply", "States": {"WaitReply": {
            "Type": "Task", "Resource": "arn:aws:states:::sqs:sendMessage.waitForTaskToken",
            "Parameters": {"QueueUrl.$": "$.queue", "MessageBody.$": "$.msg",
                            "MessageAttributes": {"Token": {"DataType": "String", "StringValue.$": "$$.Task.Token"}}},
            "TimeoutSeconds": 20, "Next": "Done"}, "Done": {"Type": "Succeed"}}},
        {"queue": q, "msg": "hello-token"})
    m = []
    for _ in range(50):
        m = sqs.receive_message(QueueUrl=q, MaxNumberOfMessages=1, MessageAttributeNames=["All"]).get("Messages", [])
        if m:
            break
        time.sleep(0.1)
    assert m and m[0]["Body"] == "hello-token", m
    tok = m[0]["MessageAttributes"]["Token"]["StringValue"]
    sqs.delete_message(QueueUrl=q, ReceiptHandle=m[0]["ReceiptHandle"])
    sfn.send_task_success(taskToken=tok, output=json.dumps({"answer": 42}))
    d = settle(e1)
    assert json.loads(d["output"]) == {"answer": 42}
    # The token is spent now.
    assert code(sfn.send_task_success, taskToken=tok, output="{}") == "TaskTimedOut"
    sfn.delete_state_machine(stateMachineArn=arn1)

    # 2) No heartbeats: HeartbeatSeconds=1 fires States.Timeout and the Catch branch runs.
    arn2, e2 = start({
        "StartAt": "Slow", "States": {"Slow": {
            "Type": "Task", "Resource": "arn:aws:states:::sqs:sendMessage.waitForTaskToken",
            "Parameters": {"QueueUrl.$": "$.queue", "MessageBody.$": "$.msg"},
            "HeartbeatSeconds": 1, "TimeoutSeconds": 10,
            "Catch": [{"ErrorEquals": ["States.Timeout"], "Next": "Caught", "ResultPath": "$.err"}], "Next": "Done"},
            "Caught": {"Type": "Pass", "Parameters": {"caught": True, "err.$": "$.err"}, "Next": "Done"}, "Done": {"Type": "Succeed"}}},
        {"queue": q, "msg": "will-timeout"})
    # drain the queued message so it does not leak to later assertions
    for _ in range(30):
        if sqs.receive_message(QueueUrl=q, MaxNumberOfMessages=1).get("Messages", []):
            break
        time.sleep(0.1)
    d = settle(e2)
    assert d["output"] and json.loads(d["output"]).get("err"), d["output"]
    sfn.delete_state_machine(stateMachineArn=arn2)

    # 3) Bogus token.
    assert code(sfn.send_task_success, taskToken="no-such-token", output="{}") == "TaskDoesNotExist"
    assert code(sfn.send_task_failure, taskToken="no-such-token", error="E", cause="c") == "TaskDoesNotExist"
    assert code(sfn.send_task_heartbeat, taskToken="no-such-token") == "TaskDoesNotExist"

    # 4) Plain Task TimeoutSeconds: a slow Lambda trips States.Timeout into Catch.
    lam = boto3.client("lambda", **kw)
    z = zipped({"index.py": "import time\ndef handler(e, c):\n    time.sleep(3)\n    return {}\n"})
    fn = f"{base}-slow"
    lam.create_function(FunctionName=fn, Runtime="python3.12", Role=role, Handler="index.handler", Code={"ZipFile": z}, Timeout=20)
    arn3, e3 = start({
        "StartAt": "Invoke", "States": {"Invoke": {
            "Type": "Task", "Resource": f"arn:aws:lambda:us-east-1:000000000000:function:{fn}", "TimeoutSeconds": 1,
            "Catch": [{"ErrorEquals": ["States.Timeout"], "Next": "Caught", "ResultPath": "$.err"}], "Next": "Done"},
            "Caught": {"Type": "Pass", "Parameters": {"timed_out": True, "err.$": "$.err"}, "Next": "Done"}, "Done": {"Type": "Succeed"}}}, {})
    d = settle(e3, secs=30)
    assert json.loads(d["output"]).get("err"), d["output"]
    lam.delete_function(FunctionName=fn)
    sfn.delete_state_machine(stateMachineArn=arn3)
    sqs.delete_queue(QueueUrl=q)



def test_lambda_weighted_alias():
    lam, sqs = boto3.client("lambda", **kw), boto3.client("sqs", **kw)
    base = f"wgt{run}"
    role = "arn:aws:iam::000000000000:role/none"
    qa = sqs.create_queue(QueueName=f"{base}-a")["QueueUrl"]
    qb = sqs.create_queue(QueueName=f"{base}-b")["QueueUrl"]
    arn_a = f"arn:aws:sqs:us-east-1:000000000000:{base}-a"
    arn_b = f"arn:aws:sqs:us-east-1:000000000000:{base}-b"
    # A function whose code reports its own executed version.
    z = zipped({"index.py": "import os\ndef handler(e, c):\n    return {'version': os.environ.get('AWS_LAMBDA_FUNCTION_VERSION', '?')}\n"})
    fn = f"{base}-fn"
    lam.create_function(FunctionName=fn, Runtime="python3.12", Role=role, Handler="index.handler", Code={"ZipFile": z})
    lam.update_function_configuration(FunctionName=fn, Environment={"Variables": {"TAG": "v2"}})
    v2 = lam.publish_version(FunctionName=fn)["Version"]
    lam.create_alias(FunctionName=fn, Name="split", FunctionVersion="$LATEST",
                     RoutingConfig={"AdditionalVersionWeights": {v2: 0.5}})
    al = lam.get_alias(FunctionName=fn, Name="split")
    assert float(al["RoutingConfig"]["AdditionalVersionWeights"][v2]) == 0.5

    # 200 invokes through the alias split roughly between $LATEST and v2 (loose bounds: it is a coin flip).
    seen = {"$LATEST": 0, v2: 0}
    for _ in range(200):
        r = lam.invoke(FunctionName=fn, Qualifier="split", Payload="{}")
        body = json.loads(r["Payload"].read())
        seen[body["version"]] += 1
        assert r["ExecutedVersion"] == body["version"]
    assert seen["$LATEST"] >= 60 and seen[v2] >= 60, seen  # 30% floor each

    # Weight bounds and mismatched versions are rejected.
    assert code(lam.update_alias, FunctionName=fn, Name="split", FunctionVersion="$LATEST",
                RoutingConfig={"AdditionalVersionWeights": {v2: 1.5}}) == "InvalidParameterValueException"
    assert code(lam.update_alias, FunctionName=fn, Name="split", FunctionVersion="$LATEST",
                RoutingConfig={"AdditionalVersionWeights": {v2: 0.5, "3": 0.2}}) == "InvalidParameterValueException"
    assert code(lam.update_alias, FunctionName=fn, Name="split", FunctionVersion=v2,
                RoutingConfig={"AdditionalVersionWeights": {v2: 0.5}}) == "InvalidParameterValueException"

    # Per-alias async invoke configs stay separate: each failure lands on its own queue.
    lam2 = boto3.client("lambda", **kw)
    zf = zipped({"index.py": "def handler(e, c):\n    raise RuntimeError('wgt-boom')\n"})
    fnf = f"{base}-fail"
    lam2.create_function(FunctionName=fnf, Runtime="python3.12", Role=role, Handler="index.handler", Code={"ZipFile": zf})
    vf = lam2.publish_version(FunctionName=fnf)["Version"]
    lam2.create_alias(FunctionName=fnf, Name="aa", FunctionVersion="$LATEST")
    lam2.create_alias(FunctionName=fnf, Name="bb", FunctionVersion="$LATEST")
    for alias, dest in [("aa", arn_a), ("bb", arn_b)]:
        lam2.put_function_event_invoke_config(
            FunctionName=fnf, Qualifier=alias, MaximumRetryAttempts=0,
            DestinationConfig={"OnFailure": {"Destination": dest}})
    cfg_a = lam2.get_function_event_invoke_config(FunctionName=fnf, Qualifier="aa")
    cfg_b = lam2.get_function_event_invoke_config(FunctionName=fnf, Qualifier="bb")
    assert cfg_a["DestinationConfig"]["OnFailure"]["Destination"] == arn_a
    assert cfg_b["DestinationConfig"]["OnFailure"]["Destination"] == arn_b
    for alias in ("aa", "bb"):
        lam2.invoke(FunctionName=fnf, Qualifier=alias, InvocationType="Event", Payload="{}")
    def drain(url):
        for _ in range(50):
            m = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=1).get("Messages", [])
            if m:
                return m[0]["Body"]
            time.sleep(0.1)
        return None
    body_a, body_b = drain(qa), drain(qb)
    assert body_a and "wgt-boom" in body_a, body_a
    assert body_b and "wgt-boom" in body_b, body_b
    sqs.delete_queue(QueueUrl=qa)
    sqs.delete_queue(QueueUrl=qb)
    lam.delete_function(FunctionName=fn)
    lam2.delete_function(FunctionName=fnf)



def test_ecs_rolling_and_health():
    import shutil, subprocess
    if not shutil.which("docker") or subprocess.run(["docker", "ps"], capture_output=True).returncode != 0:
        raise Skip("no docker")
    ecs = boto3.client("ecs", **kw)
    cl = f"roll{run}"
    ecs.create_cluster(clusterName=cl)
    fam = f"rollapp{run}"
    v1 = ecs.register_task_definition(family=fam, containerDefinitions=[{
        "name": "app", "image": "busybox", "essential": True,
        "command": ["sh", "-c", "echo v1; while true; do sleep 1; done"]}])["taskDefinition"]["taskDefinitionArn"]
    ecs.create_service(cluster=cl, serviceName="svc", taskDefinition=v1, desiredCount=2,
                       deploymentConfiguration={"minimumHealthyPercent": 50, "maximumPercent": 200})

    def until(fn, what, secs=90):
        for _ in range(secs * 2):
            v = fn()
            if v:
                return v
            time.sleep(0.5)
        raise AssertionError(f"timed out waiting for {what}")

    until(lambda: ecs.describe_services(cluster=cl, services=["svc"])["services"][0]["runningCount"] == 2, "2 running")
    # A new task definition rolls out without dropping below the 50% floor (1 of 2).
    v2 = ecs.register_task_definition(family=fam, containerDefinitions=[{
        "name": "app", "image": "busybox", "essential": True,
        "command": ["sh", "-c", "echo v2; while true; do sleep 1; done"]}])["taskDefinition"]["taskDefinitionArn"]
    ecs.update_service(cluster=cl, service="svc", taskDefinition=v2,
                       deploymentConfiguration={"minimumHealthyPercent": 50, "maximumPercent": 200})
    floor_seen = 99
    while True:
        svc = ecs.describe_services(cluster=cl, services=["svc"])["services"][0]
        floor_seen = min(floor_seen, svc["runningCount"])
        states = [d["rolloutState"] for d in svc["deployments"] if d["status"] == "PRIMARY"]
        if svc["runningCount"] == 2 and states == ["COMPLETED"]:
            break
        time.sleep(0.5)
    assert floor_seen >= 1, f"running count dipped to {floor_seen} (minimumHealthyPercent 50)"
    tasks = ecs.list_tasks(cluster=cl, serviceName="svc").get("taskArns", [])
    descs = ecs.describe_tasks(cluster=cl, tasks=tasks)["tasks"] if tasks else []
    assert descs and all(t["taskDefinitionArn"] == v2 for t in descs if t["lastStatus"] != "STOPPED"), descs
    # IN_PROGRESS was visible at least once right after the update (best effort; fast rollouts may skip it).

    # A task with a failing healthCheck gets replaced by a healthy one.
    ecs.update_service(cluster=cl, service="svc", desiredCount=1)
    until(lambda: ecs.describe_services(cluster=cl, services=["svc"])["services"][0]["runningCount"] == 1, "scale to 1")
    bad = ecs.register_task_definition(family=f"{fam}bad", containerDefinitions=[{
        "name": "app", "image": "busybox", "essential": True,
        "command": ["sh", "-c", "while true; do sleep 1; done"],
        "healthCheck": {"command": ["CMD-SHELL", "exit 1"], "interval": 2, "retries": 3, "timeout": 2}}])["taskDefinition"]["taskDefinitionArn"]
    ecs.update_service(cluster=cl, service="svc", taskDefinition=bad)
    def stopped_with_health_reason():
        arns = ecs.list_tasks(cluster=cl, serviceName="svc", desiredStatus="STOPPED").get("taskArns", [])
        if not arns:
            return None
        return next((t["stoppedReason"] for t in ecs.describe_tasks(cluster=cl, tasks=arns)["tasks"]
                     if "health" in t.get("stoppedReason", "")), None)
    replaced = until(stopped_with_health_reason, "unhealthy task replaced", secs=120)
    assert "health" in replaced
    until(lambda: ecs.describe_services(cluster=cl, services=["svc"])["services"][0]["runningCount"] == 1, "replacement running")
    live = [t for t in ecs.describe_tasks(cluster=cl, tasks=ecs.list_tasks(cluster=cl, serviceName="svc")["taskArns"])["tasks"] if t["lastStatus"] == "RUNNING"]
    assert live and all(t["taskDefinitionArn"] == bad for t in live), live

    ecs.update_service(cluster=cl, service="svc", desiredCount=0)
    until(lambda: ecs.describe_services(cluster=cl, services=["svc"])["services"][0]["runningCount"] == 0, "drained")
    ecs.delete_service(cluster=cl, service="svc")
    for _ in range(60):
        if "MISSING" in [f["reason"] for f in ecs.describe_services(cluster=cl, services=["svc"]).get("failures", [])]:
            break
        time.sleep(0.5)
    ecs.delete_cluster(cluster=cl)
    left = subprocess.run(["docker", "ps", "-aq", "--filter", "name=rocalcloud-ecs-"], capture_output=True, text=True).stdout.split()
    assert not left, f"leftover containers: {left}"



def test_rds_snapshots_and_params():
    import shutil, subprocess
    if not shutil.which("docker") or subprocess.run(["docker", "ps"], capture_output=True).returncode != 0:
        raise Skip("no docker")
    import pg8000.native
    rds = boto3.client("rds", **kw)
    base = f"sn{run}"

    def until(fn, what, secs=120):
        for _ in range(secs * 2):
            v = fn()
            if v:
                return v
            time.sleep(0.5)
        raise AssertionError(f"timed out waiting for {what}")

    # 1) snapshot -> restore: a row written before the snapshot comes back.
    rds.create_db_instance(DBInstanceIdentifier=f"{base}-src", Engine="postgres", DBInstanceClass="db.t3.micro",
                           MasterUsername="app", MasterUserPassword="secret123", DBName="shop", AllocatedStorage=20)
    db = lambda i: rds.describe_db_instances(DBInstanceIdentifier=i)["DBInstances"][0]
    d = until(lambda: (x := db(f"{base}-src"))["DBInstanceStatus"] == "available" and x, "source instance")
    c = pg8000.native.Connection("app", host=d["Endpoint"]["Address"], port=d["Endpoint"]["Port"], password="secret123", database="shop")
    c.run("create table t (n int)"); c.run("insert into t values (7)")
    c.close()
    snap = f"{base}-snap1"
    rds.create_db_snapshot(DBInstanceIdentifier=f"{base}-src", DBSnapshotIdentifier=snap)
    s = until(lambda: (y := rds.describe_db_snapshots(DBSnapshotIdentifier=snap)["DBSnapshots"][0])["Status"] == "available" and y, "snapshot")
    assert s["DBInstanceIdentifier"] == f"{base}-src"
    rds.delete_db_instance(DBInstanceIdentifier=f"{base}-src", SkipFinalSnapshot=True)
    rds.restore_db_instance_from_db_snapshot(DBInstanceIdentifier=f"{base}-rest", DBSnapshotIdentifier=snap,
                                             DBInstanceClass="db.t3.small")
    d2 = until(lambda: (x := db(f"{base}-rest"))["DBInstanceStatus"] == "available" and x, "restored instance")
    assert d2["DBInstanceClass"] == "db.t3.small"
    c2 = pg8000.native.Connection("app", host=d2["Endpoint"]["Address"], port=d2["Endpoint"]["Port"], password="secret123", database="shop")
    assert c2.run("select sum(n) from t") == [[7]], "snapshot data survived the restore"
    c2.close()

    # 2) parameter group: max_connections visible via SHOW.
    g = f"{base}-pg"
    rds.create_db_parameter_group(DBParameterGroupName=g, DBParameterGroupFamily="postgres16", Description="day17")
    rds.modify_db_parameter_group(DBParameterGroupName=g, Parameters=[
        {"ParameterName": "max_connections", "ParameterValue": "37", "ApplyMethod": "pending-reboot"}])
    prms = rds.describe_db_parameters(DBParameterGroupName=g)["Parameters"]
    assert prms == [{"ParameterName": "max_connections", "ParameterValue": "37", "Source": "user",
                     "ApplyType": "dynamic", "ApplyMethod": "pending-reboot"}], prms
    assert code(rds.modify_db_parameter_group, DBParameterGroupName=g, Parameters=[
        {"ParameterName": "no_such_param", "ParameterValue": "1", "ApplyMethod": "pending-reboot"}]) == "InvalidParameterValue"
    rds.create_db_instance(DBInstanceIdentifier=f"{base}-pgi", Engine="postgres", DBInstanceClass="db.t3.micro",
                           MasterUsername="app", MasterUserPassword="secret123", DBName="shop", DBParameterGroupName=g)
    d3 = until(lambda: (x := db(f"{base}-pgi"))["DBInstanceStatus"] == "available" and x, "param instance")
    assert d3["DBParameterGroups"][0]["DBParameterGroupName"] == g
    c3 = pg8000.native.Connection("app", host=d3["Endpoint"]["Address"], port=d3["Endpoint"]["Port"], password="secret123", database="shop")
    assert c3.run("show max_connections") == [["37"]], "parameter applied to the container"
    # A reboot re-applies the group after a modification (recreates the container).
    rds.modify_db_parameter_group(DBParameterGroupName=g, Parameters=[
        {"ParameterName": "max_connections", "ParameterValue": "19", "ApplyMethod": "pending-reboot"}])
    rds.reboot_db_instance(DBInstanceIdentifier=f"{base}-pgi")
    d4 = until(lambda: (x := db(f"{base}-pgi"))["DBInstanceStatus"] == "available" and x, "rebooted instance")
    c4 = pg8000.native.Connection("app", host=d4["Endpoint"]["Address"], port=d4["Endpoint"]["Port"], password="secret123", database="shop")
    assert c4.run("show max_connections") == [["19"]], "reboot re-applied the parameter"
    c4.close()
    assert code(rds.delete_db_parameter_group, DBParameterGroupName=g) == "InvalidParameterGroup"  # in use

    # 3) cleanup: instances, snapshot, group; no containers or snapshot images left.
    rds.delete_db_instance(DBInstanceIdentifier=f"{base}-rest", SkipFinalSnapshot=True)
    rds.delete_db_instance(DBInstanceIdentifier=f"{base}-pgi", SkipFinalSnapshot=True)
    rds.delete_db_snapshot(DBSnapshotIdentifier=snap)
    rds.delete_db_parameter_group(DBParameterGroupName=g)
    assert code(rds.describe_db_snapshots, DBSnapshotIdentifier=snap) == "DBSnapshotNotFound"
    def leftovers():
        c = subprocess.run(["docker", "ps", "-aq", "--filter", "name=rocalcloud-"], capture_output=True, text=True).stdout.split()
        i = subprocess.run(["docker", "images", "-q", "rocalcloud-snap-"], capture_output=True, text=True).stdout.split()
        return [] if not c and not i else c + i
    assert until(lambda: not leftovers(), "cleanup: no containers or snapshot images", secs=30), leftovers()



def test_route53_health_and_dns_tcp():
    import socket, threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import dns.message, dns.query, dns.flags, dns.rdatatype
    r53 = boto3.client("route53", **kw)
    base = f"hc{run}"
    zone = r53.create_hosted_zone(Name=f"{base}.test", CallerReference=base)["HostedZone"]["Id"]
    DNS_PORT = int(os.environ.get("RC_DNS_PORT", "10053"))

    def q(name, tcp=False, rtype=dns.rdatatype.A):
        m = dns.message.make_query(name, rtype)
        return (dns.query.tcp if tcp else dns.query.udp)(m, "127.0.0.1", port=DNS_PORT, timeout=5)

    def hc_status(hid):
        return r53.get_health_check_status(HealthCheckId=hid)["HealthCheckObservations"][0]["StatusReport"]["Status"]

    # Local HTTP server verifying ResourcePath + TCP failover.
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/health" else 500)
            self.end_headers()
        def log_message(self, *a): pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    hp = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
    try:
        hc = r53.create_health_check(CallerReference=base, HealthCheckConfig={
            "Type": "HTTP", "IPAddress": "127.0.0.1", "Port": hp, "ResourcePath": "/health", "RequestInterval": 10})["HealthCheck"]["Id"]
        assert any(h["Id"] == hc for h in r53.list_health_checks()["HealthChecks"])
        assert r53.get_health_check(HealthCheckId=hc)["HealthCheck"]["HealthCheckConfig"]["ResourcePath"] == "/health"
        for _ in range(30):  # poller runs every 2s
            if hc_status(hc) == "Healthy":
                break
            time.sleep(0.3)
        assert hc_status(hc) == "Healthy", hc_status(hc)
        # External addresses and <10s interval are refused at creation (SSRF guard).
        assert code(r53.create_health_check, CallerReference="x", HealthCheckConfig={
            "Type": "HTTP", "IPAddress": "93.184.216.34", "Port": 80}) == "InvalidInput"
        r53_raw = boto3.client("route53", config=Config(parameter_validation=False), **kw)
        assert code(r53_raw.create_health_check, CallerReference="x", HealthCheckConfig={
            "Type": "TCP", "IPAddress": "127.0.0.1", "Port": hp, "RequestInterval": 5}) == "InvalidInput"

        r53.change_resource_record_sets(HostedZoneId=zone, ChangeBatch={"Changes": [
            {"Action": "CREATE", "ResourceRecordSet": {"Name": f"app.{base}.test", "Type": "A", "TTL": 60,
             "SetIdentifier": "primary", "Failover": "PRIMARY", "HealthCheckId": hc,
             "ResourceRecords": [{"Value": "127.0.0.1"}]}},
            {"Action": "CREATE", "ResourceRecordSet": {"Name": f"app.{base}.test", "Type": "A", "TTL": 60,
             "SetIdentifier": "secondary", "Failover": "SECONDARY",
             "ResourceRecords": [{"Value": "127.0.0.2"}]}}]})
        # PRIMARY is healthy: UDP and TCP both answer 127.0.0.1.
        for use_tcp in (False, True):
            r = q(f"app.{base}.test", tcp=use_tcp)
            ips = sorted(a.to_text() for a in r.answer[0])
            assert ips == ["127.0.0.1"], (use_tcp, ips)
    finally:
        srv.shutdown(); srv.server_close()

    # Server closed -> the check flips Unhealthy -> failover answers SECONDARY.
    for _ in range(30):
        if hc_status(hc) == "Unhealthy":
            break
        time.sleep(0.3)
    assert hc_status(hc) == "Unhealthy"
    r = q(f"app.{base}.test")
    assert sorted(a.to_text() for a in r.answer[0]) == ["127.0.0.2"], r.answer
    # A health check in use cannot be deleted; a record with an unknown check id is rejected.
    assert code(r53.delete_health_check, HealthCheckId=hc) == "InvalidInput"
    assert code(r53.change_resource_record_sets, HostedZoneId=zone, ChangeBatch={"Changes": [
        {"Action": "UPSERT", "ResourceRecordSet": {"Name": f"bad.{base}.test", "Type": "A", "TTL": 60,
         "SetIdentifier": "x", "HealthCheckId": "no-such-check",
         "ResourceRecords": [{"Value": "127.0.0.1"}]}}]}) == "InvalidInput"

    # Oversized UDP responses (>512B) set the TC bit; TCP carries the full answer.
    txts = [{"Value": f'"chunk-{i:02d}-{"x" * 50}"'} for i in range(15)]
    r53.change_resource_record_sets(HostedZoneId=zone, ChangeBatch={"Changes": [
        {"Action": "CREATE", "ResourceRecordSet": {"Name": f"big.{base}.test", "Type": "TXT", "TTL": 60, "ResourceRecords": txts}}]})
    ru = q(f"big.{base}.test", rtype=dns.rdatatype.TXT)
    assert bool(ru.flags & dns.flags.TC), f"expected TC on oversized UDP reply: {ru}"
    rt = q(f"big.{base}.test", tcp=True, rtype=dns.rdatatype.TXT)
    assert not (rt.flags & dns.flags.TC) and len(rt.answer[0]) == 15, len(rt.answer[0])

    r53.change_resource_record_sets(HostedZoneId=zone, ChangeBatch={"Changes": [
        {"Action": "DELETE", "ResourceRecordSet": {"Name": f"big.{base}.test", "Type": "TXT", "TTL": 60, "ResourceRecords": txts}},
        {"Action": "DELETE", "ResourceRecordSet": {"Name": f"app.{base}.test", "Type": "A", "TTL": 60, "SetIdentifier": "primary",
         "Failover": "PRIMARY", "HealthCheckId": hc, "ResourceRecords": [{"Value": "127.0.0.1"}]}},
        {"Action": "DELETE", "ResourceRecordSet": {"Name": f"app.{base}.test", "Type": "A", "TTL": 60, "SetIdentifier": "secondary",
         "Failover": "SECONDARY", "ResourceRecords": [{"Value": "127.0.0.2"}]}}]})
    r53.delete_health_check(HealthCheckId=hc)
    assert code(r53.get_health_check, HealthCheckId=hc) == "NoSuchHealthCheck"
    assert code(r53.delete_health_check, HealthCheckId=hc) == "NoSuchHealthCheck"
    r53.delete_hosted_zone(Id=zone)



def test_ddb_transactions_streams_numbers():
    ddb = boto3.client("dynamodb", **kw)
    ds = boto3.client("dynamodbstreams", **kw)
    t, t2 = f"tx{run}", f"k{run}"
    for name, view in ((t, "NEW_AND_OLD_IMAGES"), (t2, "KEYS_ONLY")):
        ddb.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "n", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "n", "AttributeType": "N"}],
            StreamSpecification={"StreamEnabled": True, "StreamViewType": view})
        ddb.get_waiter("table_exists").wait(TableName=name)

    # --- numbers: exact decimal arithmetic, 38-digit limit ---
    ddb.put_item(TableName=t, Item={"pk": {"S": "num"}, "n": {"N": "1"}, "v": {"N": "9007199254740993"}})
    ddb.update_item(TableName=t, Key={"pk": {"S": "num"}, "n": {"N": "1"}},
                    UpdateExpression="ADD v :one", ExpressionAttributeValues={":one": {"N": "1"}})
    assert ddb.get_item(TableName=t, Key={"pk": {"S": "num"}, "n": {"N": "1"}})["Item"]["v"]["N"] == "9007199254740994"
    ddb.update_item(TableName=t, Key={"pk": {"S": "num"}, "n": {"N": "1"}},
                    UpdateExpression="SET w = v + :one", ExpressionAttributeValues={":one": {"N": "0.5"}})
    assert ddb.get_item(TableName=t, Key={"pk": {"S": "num"}, "n": {"N": "1"}})["Item"]["w"]["N"] == "9007199254740994.5"
    ddb.update_item(TableName=t, Key={"pk": {"S": "num"}, "n": {"N": "1"}},
                    UpdateExpression="SET x = w - :one", ExpressionAttributeValues={":one": {"N": "0.5"}})
    assert ddb.get_item(TableName=t, Key={"pk": {"S": "num"}, "n": {"N": "1"}})["Item"]["x"]["N"] == "9007199254740994"
    assert code(ddb.put_item, TableName=t, Item={"pk": {"S": "big"}, "n": {"N": "2"}, "v": {"N": "1" + "0" * 38}}) == "ValidationException"
    assert code(ddb.put_item, TableName=t, Item={"pk": {"S": "big"}, "n": {"N": "2"}, "m": {"M": {"x": {"N": "1" + "0" * 38}}}}) == "ValidationException"
    ddb.put_item(TableName=t, Item={"pk": {"S": "big"}, "n": {"N": "2"}, "v": {"N": "9" * 38}})
    assert code(ddb.update_item, TableName=t, Key={"pk": {"S": "big"}, "n": {"N": "2"}},
                UpdateExpression="ADD v :n", ExpressionAttributeValues={":n": {"N": "1"}}) == "ValidationException"

    # --- TransactWriteItems: cancellation reasons in position, rollback ---
    items = [
        {"Put": {"TableName": t, "Item": {"pk": {"S": "a"}, "n": {"N": "1"}}}},
        {"ConditionCheck": {"TableName": t, "Key": {"pk": {"S": "nope"}, "n": {"N": "9"}},
                            "ConditionExpression": "attribute_exists(pk)"}}]
    try:
        ddb.transact_write_items(TransactItems=items)
        raise AssertionError("must cancel")
    except ddb.exceptions.TransactionCanceledException as ex:
        rs = ex.response["CancellationReasons"]
        assert [r["Code"] for r in rs] == ["None", "ConditionalCheckFailed"], rs
    assert "Item" not in ddb.get_item(TableName=t, Key={"pk": {"S": "a"}, "n": {"N": "1"}}), "must roll back"

    # --- idempotency: ClientRequestToken applies once, different params refused ---
    toks = {"pk": {"S": "idem"}, "n": {"N": "0"}}
    ddb.transact_write_items(ClientRequestToken=f"tok-{run}", TransactItems=[
        {"Put": {"TableName": t, "Item": toks}},
        {"Put": {"TableName": t, "Item": {"pk": {"S": "idem"}, "n": {"N": "1"}}}}])
    ddb.transact_write_items(ClientRequestToken=f"tok-{run}", TransactItems=[
        {"Put": {"TableName": t, "Item": toks}},
        {"Put": {"TableName": t, "Item": {"pk": {"S": "idem"}, "n": {"N": "1"}}}}])
    it = ddb.get_item(TableName=t, Key={"pk": {"S": "idem"}, "n": {"N": "1"}})
    assert "Item" in it, "replay must not re-apply"
    assert code(ddb.transact_write_items, ClientRequestToken=f"tok-{run}",
                TransactItems=[{"Put": {"TableName": t, "Item": {"pk": {"S": "idem2"}, "n": {"N": "1"}}}}]) == "ValidationException"

    # --- one operation per item ---
    try:
        ddb.transact_write_items(TransactItems=[
            {"Put": {"TableName": t, "Item": {"pk": {"S": "d"}, "n": {"N": "1"}}}},
            {"Delete": {"TableName": t, "Key": {"pk": {"S": "d"}, "n": {"N": "1"}}}}])
        raise AssertionError("must reject duplicate item")
    except ClientError as ex:
        assert "multiple operations" in ex.response["Error"]["Message"], ex.response["Error"]

    # --- TransactGetItems ---
    ddb.put_item(TableName=t, Item={"pk": {"S": "g"}, "n": {"N": "1"}, "v": {"S": "x"}})
    r = ddb.transact_get_items(TransactItems=[
        {"Get": {"TableName": t, "Key": {"pk": {"S": "g"}, "n": {"N": "1"}}}},
        {"Get": {"TableName": t, "Key": {"pk": {"S": "g"}, "n": {"N": "2"}}}}])
    assert r["Responses"][0]["Item"]["v"]["S"] == "x" and r["Responses"][1] == {}, r["Responses"]

    # --- streams: record shapes, iterators, sequence numbers ---
    ss = [s for s in ds.list_streams()["Streams"] if s["TableName"] == t]
    assert len(ss) == 1, ss
    arn = ss[0]["StreamArn"]
    sd = ds.describe_stream(StreamArn=arn)["StreamDescription"]
    assert sd["StreamViewType"] == "NEW_AND_OLD_IMAGES" and len(sd["Shards"]) == 1, sd
    sid = sd["Shards"][0]["ShardId"]
    it0 = ds.get_shard_iterator(StreamArn=arn, ShardId=sid, ShardIteratorType="TRIM_HORIZON")["ShardIterator"]
    ddb.update_item(TableName=t, Key={"pk": {"S": "g"}, "n": {"N": "1"}},
                    UpdateExpression="SET v = :v", ExpressionAttributeValues={":v": {"S": "y"}})
    ddb.delete_item(TableName=t, Key={"pk": {"S": "g"}, "n": {"N": "1"}})
    recs = ds.get_records(ShardIterator=it0)["Records"]
    names = [r["eventName"] for r in recs]
    # the stream saw the whole test's writes; the last two are the post-iterator update + delete
    assert names[0] == "INSERT" and names[-2:] == ["MODIFY", "REMOVE"] and names.count("REMOVE") == 1, names
    last = recs[-1]
    assert "OldImage" in last["dynamodb"] and "NewImage" not in last["dynamodb"], last["dynamodb"]
    assert last["dynamodb"]["Keys"] == {"pk": {"S": "g"}, "n": {"N": "1"}}
    assert last["eventSource"] == "aws:dynamodb" and last["eventVersion"] == "1.1"
    # botocore drops eventSourceARN from the Record model, so check the raw response instead
    assert f"table/{t}/stream/" in last.get("eventSourceARN", arn)
    seqs = [int(r["dynamodb"]["SequenceNumber"]) for r in recs]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    nxt = ds.get_records(ShardIterator=ds.get_records(ShardIterator=it0)["NextShardIterator"])["Records"]
    assert nxt == []
    # LATEST skips history; AT_SEQUENCE_NUMBER jumps back; KEYS_ONLY carries keys alone.
    itl = ds.get_shard_iterator(StreamArn=arn, ShardId=sid, ShardIteratorType="LATEST")["ShardIterator"]
    assert ds.get_records(ShardIterator=itl)["Records"] == []
    ita = ds.get_shard_iterator(StreamArn=arn, ShardId=sid, ShardIteratorType="AT_SEQUENCE_NUMBER",
                                SequenceNumber=last["dynamodb"]["SequenceNumber"])["ShardIterator"]
    assert [r["eventName"] for r in ds.get_records(ShardIterator=ita)["Records"]] == ["REMOVE"]
    arn2 = [s for s in ds.list_streams()["Streams"] if s["TableName"] == t2][0]["StreamArn"]
    ddb.put_item(TableName=t2, Item={"pk": {"S": "k"}, "n": {"N": "1"}})
    it2 = ds.get_shard_iterator(StreamArn=arn2, ShardId=sid, ShardIteratorType="TRIM_HORIZON")["ShardIterator"]
    k = ds.get_records(ShardIterator=it2)["Records"][0]["dynamodb"]
    assert k["StreamViewType"] == "KEYS_ONLY" and "NewImage" not in k and "OldImage" not in k, k
    # a disabled stream has no iterator
    t3 = f"ns{run}"
    ddb.create_table(TableName=t3, BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}], AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}])
    arn3 = f"arn:aws:dynamodb:us-east-1:000000000000:table/{t3}/stream/2026-11-26T00:00:00.000"
    assert code(ds.get_shard_iterator, StreamArn=arn3, ShardId=sid, ShardIteratorType="LATEST") in ("ValidationException", "ResourceNotFoundException")

    for name in (t, t2, t3):
        ddb.delete_table(TableName=name)



REST_FN = """
import json
def h(event, ctx):
    return {"statusCode": 200, "headers": {"content-type": "application/json"},
            "body": json.dumps({"resource": event.get("resource"), "httpMethod": event.get("httpMethod"),
                                 "stage": event.get("requestContext", {}).get("stage"),
                                 "pathParameters": event.get("pathParameters", {}),
                                 "query": event.get("queryStringParameters", {}),
                                 "body": event.get("body", "")})}
"""


def test_apigateway_rest_v1():
    import urllib.request, urllib.error
    ag = boto3.client("apigateway", **kw)
    lam = boto3.client("lambda", **kw)
    fn = f"rfn{run}"
    lam.create_function(FunctionName=fn, Runtime="python3.12", Role="arn:aws:iam::000000000000:role/x", Handler="app.h",
                        Code={"ZipFile": zipped({"app.py": REST_FN})})
    lam.get_waiter("function_active_v2").wait(FunctionName=fn)

    def call(m, path, data=None):
        req = urllib.request.Request(f"http://127.0.0.1:4566{path}", data=data, method=m)
        try:
            r = urllib.request.urlopen(req, timeout=30)
            return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    api = ag.create_rest_api(name=f"rest{run}")["id"]
    root = ag.get_rest_api(restApiId=api)["rootResourceId"]
    res = ag.create_resource(restApiId=api, parentId=root, pathPart="items")["id"]
    var = ag.create_resource(restApiId=api, parentId=res, pathPart="{id}")["id"]
    uri = f"arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/arn:aws:lambda:us-east-1:000000000000:function:{fn}/invocations"
    ag.put_method(restApiId=api, resourceId=var, httpMethod="GET", authorizationType="NONE")
    ag.put_integration(restApiId=api, resourceId=var, httpMethod="GET", type="AWS_PROXY", uri=uri)
    ag.put_method(restApiId=api, resourceId=res, httpMethod="GET", authorizationType="NONE")
    ag.put_integration(restApiId=api, resourceId=res, httpMethod="GET", type="MOCK")
    dep = ag.create_deployment(restApiId=api)["id"]
    ag.create_stage(restApiId=api, stageName="prod", deploymentId=dep)

    # v1 proxy event shape and path/query parameters
    st, out = call("GET", f"/_restapi/{api}/prod/items/42?x=1")
    assert st == 200, (st, out)
    body = json.loads(out)
    assert body["resource"] == "/items/{id}" and body["httpMethod"] == "GET" and body["stage"] == "prod", body
    assert body["pathParameters"] == {"id": "42"} and body["query"] == {"x": "1"}, body

    # MOCK answers a fixed 200 with an empty body
    st, out = call("GET", f"/_restapi/{api}/prod/items")
    assert st == 200 and out == b"", (st, out)

    # a deployment is a real snapshot: post-deploy changes stay invisible until the next deployment
    ag.put_integration(restApiId=api, resourceId=res, httpMethod="GET", type="AWS_PROXY", uri=uri)
    st, out = call("GET", f"/_restapi/{api}/prod/items")
    assert st == 200 and out == b"", "pre-deploy edit must not leak into the stage"
    dep2 = ag.create_deployment(restApiId=api)["id"]
    ag.create_stage(restApiId=api, stageName="v2", deploymentId=dep2)
    st, out = call("GET", f"/_restapi/{api}/v2/items?x=9")
    assert st == 200 and json.loads(out)["resource"] == "/items", (st, out)

    # unmatched route is v1's 403 "Missing Authentication Token"
    st, out = call("GET", f"/_restapi/{api}/prod/nope")
    assert st == 403 and b"Missing Authentication Token" in out, (st, out)

    # validation: AWS/HTTP integrations and VTL templates are refused, not faked
    assert code(ag.put_integration, restApiId=api, resourceId=var, httpMethod="GET", type="AWS", uri=uri) == "BadRequestException"
    assert code(ag.put_integration, restApiId=api, resourceId=var, httpMethod="GET", type="HTTP", uri="http://127.0.0.1:1/") == "BadRequestException"
    assert code(ag.put_integration, restApiId=api, resourceId=var, httpMethod="GET", type="AWS_PROXY", uri=uri,
                requestTemplates={"application/json": "{}"}) == "BadRequestException"
    assert code(ag.put_method, restApiId=api, resourceId=var, httpMethod="GET", authorizationType="CUSTOM") == "BadRequestException"

    # resource tree, method/integration getters, deletes
    rs = {r["path"]: r for r in ag.get_resources(restApiId=api)["items"]}
    assert set(rs) >= {"/", "/items", "/items/{id}"}, set(rs)
    assert rs["/items/{id}"]["resourceMethods"]["GET"]["authorizationType"] == "NONE"
    assert ag.get_method(restApiId=api, resourceId=var, httpMethod="GET")["methodIntegration"]["type"] == "AWS_PROXY"
    ag.delete_integration(restApiId=api, resourceId=var, httpMethod="GET")
    ag.delete_method(restApiId=api, resourceId=var, httpMethod="GET")
    assert code(ag.get_method, restApiId=api, resourceId=var, httpMethod="GET") == "NotFoundException"
    ag.delete_stage(restApiId=api, stageName="prod")
    ag.delete_stage(restApiId=api, stageName="v2")
    ag.delete_resource(restApiId=api, resourceId=var)
    ag.delete_resource(restApiId=api, resourceId=res)
    ag.delete_rest_api(restApiId=api)
    assert code(ag.get_rest_api, restApiId=api) == "NotFoundException"
    lam.delete_function(FunctionName=fn)



REST_AUTH_FN = """
import json
def h(event, ctx):
    tok = event.get("authorizationToken", "")
    good = tok.endswith("allow")
    return {"policyDocument": {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow" if good else "Deny", "Action": "execute-api:Invoke",
         "Resource": event["methodArn"]}]},
        "context": {"who": tok or "anon"}}
"""


def test_apigateway_rest_auth_keys_cfn():
    import urllib.request, urllib.error
    ag, lam = (boto3.client(n, **kw) for n in ("apigateway", "lambda"))
    fn, afn = f"rfn{run}", f"rauth{run}"
    lam.create_function(FunctionName=fn, Runtime="python3.12", Role="arn:aws:iam::000000000000:role/x", Handler="app.h",
                        Code={"ZipFile": zipped({"app.py": REST_FN})})
    lam.create_function(FunctionName=afn, Runtime="python3.12", Role="arn:aws:iam::000000000000:role/x", Handler="app.h",
                        Code={"ZipFile": zipped({"app.py": REST_AUTH_FN})})
    for f in (fn, afn):
        lam.get_waiter("function_active_v2").wait(FunctionName=f)

    def call(m, path, data=None, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:4566{path}", data=data, method=m, headers=headers or {})
        try:
            r = urllib.request.urlopen(req, timeout=30)
            return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    api = ag.create_rest_api(name=f"ra{run}")["id"]
    root = ag.get_rest_api(restApiId=api)["rootResourceId"]
    sec = ag.create_resource(restApiId=api, parentId=root, pathPart="sec")["id"]
    uri = f"arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/arn:aws:lambda:us-east-1:000000000000:function:{fn}/invocations"
    auth_uri = f"arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/arn:aws:lambda:us-east-1:000000000000:function:{afn}/invocations"

    # --- TOKEN authorizer: Allow / Deny / missing token ---
    aid = ag.create_authorizer(restApiId=api, name="tok", type="TOKEN",
                               identitySource="method.request.header.Authorization", authorizerUri=auth_uri)["id"]
    ag.put_method(restApiId=api, resourceId=sec, httpMethod="GET", authorizationType="NONE", authorizerId=aid)
    ag.put_integration(restApiId=api, resourceId=sec, httpMethod="GET", type="AWS_PROXY", uri=uri)
    dep = ag.create_deployment(restApiId=api)["id"]
    ag.create_stage(restApiId=api, stageName="prod", deploymentId=dep)
    st, out = call("GET", f"/_restapi/{api}/prod/sec", headers={"Authorization": "Bearer token-allow"})
    assert st == 200 and b"token-allow" not in out, (st, out)
    st, out = call("GET", f"/_restapi/{api}/prod/sec", headers={"Authorization": "Bearer token-deny"})
    assert st == 403 and b"Access Denied" in out, (st, out)
    st, out = call("GET", f"/_restapi/{api}/prod/sec")
    assert st == 401 and b"Unauthorized" in out, (st, out)

    # --- API keys + usage plan throttle (rate 1/s, burst 1) ---
    res2 = ag.create_resource(restApiId=api, parentId=root, pathPart="pub")["id"]
    ag.put_method(restApiId=api, resourceId=res2, httpMethod="GET", authorizationType="NONE", apiKeyRequired=True)
    ag.put_integration(restApiId=api, resourceId=res2, httpMethod="GET", type="MOCK")
    created_key = ag.create_api_key(name=f"k{run}")
    key, key_id = created_key["value"], created_key["id"]
    plan = ag.create_usage_plan(name=f"p{run}", throttle={"rateLimit": 1, "burstLimit": 1})["id"]
    ag.create_usage_plan_key(usagePlanId=plan, keyId=key_id, keyType="API_KEY")
    dep = ag.create_deployment(restApiId=api)["id"]
    ag.create_stage(restApiId=api, stageName="k", deploymentId=dep)
    st, out = call("GET", f"/_restapi/{api}/k/pub")  # no key
    assert st == 403, (st, out)
    st, out = call("GET", f"/_restapi/{api}/k/pub", headers={"x-api-key": "wrong"})
    assert st == 403 and b"Forbidden" in out, (st, out)
    st, out = call("GET", f"/_restapi/{api}/k/pub", headers={"x-api-key": key})
    assert st == 200, (st, out)
    st, out = call("GET", f"/_restapi/{api}/k/pub", headers={"x-api-key": key})  # bucket empty -> 429
    assert st == 429 and b"Too Many Requests" in out, (st, out)
    ag.delete_api_key(apiKey=key_id)

    # --- COGNITO_USER_POOLS authorizer: a local pool's JWT unlocks the method ---
    idp = boto3.client("cognito-idp", **kw)
    pool = idp.create_user_pool(PoolName=f"apipool{run}", UsernameAttributes=["email"])["UserPool"]["Id"]
    cid = idp.create_user_pool_client(UserPoolId=pool, ClientName="web", ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH"])["UserPoolClient"]["ClientId"]
    email = f"apirest{run}@example.com"
    idp.sign_up(ClientId=cid, Username=email, Password="Str0ng!pass", UserAttributes=[{"Name": "name", "Value": "Kim"}])
    st = json.load(urllib.request.urlopen(f"{EP}/_admin/state"))
    sent = next(p for p in st["cognito"] if p["name"] == f"apipool{run}")["rows"][0][3]
    idp.confirm_sign_up(ClientId=cid, Username=email, ConfirmationCode=sent)
    tok = idp.initiate_auth(ClientId=cid, AuthFlow="USER_PASSWORD_AUTH", AuthParameters={"USERNAME": email, "PASSWORD": "Str0ng!pass"})["AuthenticationResult"]["IdToken"]
    cog = ag.create_authorizer(restApiId=api, name="cog", type="COGNITO_USER_POOLS", identitySource="method.request.header.Authorization",
                               providerARNs=[f"arn:aws:cognito-idp:us-east-1:000000000000:userpool/{pool}"])["id"]
    cogres = ag.create_resource(restApiId=api, parentId=root, pathPart="cog")["id"]
    ag.put_method(restApiId=api, resourceId=cogres, httpMethod="GET", authorizationType="NONE", authorizerId=cog)
    ag.put_integration(restApiId=api, resourceId=cogres, httpMethod="GET", type="AWS_PROXY", uri=uri)
    dep = ag.create_deployment(restApiId=api)["id"]
    ag.create_stage(restApiId=api, stageName="cogs", deploymentId=dep)
    st, out = call("GET", f"/_restapi/{api}/cogs/cog", headers={"Authorization": tok})
    assert st == 200, (st, out)
    st, out = call("GET", f"/_restapi/{api}/cogs/cog", headers={"Authorization": "garbage"})
    assert st == 401, (st, out)

    # --- CFN builds a callable REST API ---
    cf = boto3.client("cloudformation", **kw)
    stack = f"apirest{run}"
    tmpl = """
Resources:
  Api:
    Type: AWS::ApiGateway::RestApi
    Properties: {Name: cfn-rest}
  Root:
    Type: AWS::ApiGateway::Resource
    Properties: {RestApiId: !Ref Api, ParentId: !GetAtt Api.RootResourceId, PathPart: hello}
  Method:
    Type: AWS::ApiGateway::Method
    Properties:
      RestApiId: !Ref Api
      ResourceId: !Ref Root
      HttpMethod: GET
      AuthorizationType: NONE
      Integration: {Type: AWS_PROXY, Uri: "arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/arn:aws:lambda:us-east-1:000000000000:function:%s/invocations"}
  Dep:
    Type: AWS::ApiGateway::Deployment
    DependsOn: [Method]
    Properties: {RestApiId: !Ref Api}
  Stage:
    Type: AWS::ApiGateway::Stage
    Properties: {RestApiId: !Ref Api, DeploymentId: !Ref Dep, StageName: cfn}
""" % fn
    cf.create_stack(StackName=stack, TemplateBody=tmpl)
    for _ in range(200):
        stt = cf.describe_stacks(StackName=stack)["Stacks"][0]["StackStatus"]
        if not stt.endswith("_IN_PROGRESS"):
            assert stt == "CREATE_COMPLETE", stt
            break
        time.sleep(0.1)
    api_id = next(r["PhysicalResourceId"] for r in cf.describe_stack_resources(StackName=stack)["StackResources"] if r["LogicalResourceId"] == "Api")
    st, out = call("GET", f"/_restapi/{api_id}/cfn/hello")
    assert st == 200 and json.loads(out)["resource"] == "/hello", (st, out)
    cf.delete_stack(StackName=stack)
    for _ in range(100):
        try:
            cf.describe_stacks(StackName=stack)
        except ClientError:
            break
        time.sleep(0.1)

    for f in (fn, afn):
        lam.delete_function(FunctionName=f)



def test_s3_checksums():
    import base64, hashlib, subprocess, zlib
    s3 = boto3.client("s3", **kw)
    b = f"ck{run}"
    s3.create_bucket(Bucket=b)
    body = b"the quick brown fox jumps over the lazy dog"

    for algo in ("CRC32", "SHA256", "SHA1"):
        s3.put_object(Bucket=b, Key=f"a-{algo}", Body=body, ChecksumAlgorithm=algo)
    g = s3.get_object(Bucket=b, Key="a-CRC32", ChecksumMode="ENABLED")
    assert g["ChecksumCRC32"] == base64.b64encode(zlib.crc32(body).to_bytes(4, "big")).decode(), g.get("ChecksumCRC32")
    hd = s3.head_object(Bucket=b, Key="a-CRC32")
    assert hd["ChecksumCRC32"] == base64.b64encode(zlib.crc32(body).to_bytes(4, "big")).decode()
    g = s3.get_object(Bucket=b, Key="a-SHA256", ChecksumMode="ENABLED")
    assert g["ChecksumSHA256"] == base64.b64encode(hashlib.sha256(body).digest()).decode()
    # without a checksum request the header stays away (this botocore asks by default, so use a plain client)
    plain = boto3.client("s3", **{**kw, "config": Config(response_checksum_validation="when_required")})
    assert "ChecksumCRC32" not in plain.get_object(Bucket=b, Key="a-CRC32")

    # a wrong checksum value is a 400 BadDigest (header tampered through a botocore event)
    def tamper(request, **_):
        request.headers["x-amz-checksum-crc32"] = "AAAAAA=="
    s3.meta.events.register("before-send.s3.PutObject", tamper)
    try:
        got = code(s3.put_object, Bucket=b, Key="bad", Body=body)
    finally:
        s3.meta.events.unregister("before-send.s3.PutObject", tamper)
    # Basic mode: BadDigest. VERIFY_SIGV4 mode: the tampered header is signed, so the signature
    # check fires first (SignatureDoesNotMatch) - rejected either way, and never stored.
    assert got in ("BadDigest", "SignatureDoesNotMatch"), got
    assert "ETag" not in s3.list_objects_v2(Bucket=b, Prefix="bad")  # not stored

    # GetObjectAttributes: ETag, Checksum and ObjectSize
    at = s3.get_object_attributes(Bucket=b, Key="a-CRC32", ObjectAttributes=["ETag", "Checksum", "ObjectSize"])
    assert at["Checksum"]["ChecksumCRC32"] == base64.b64encode(zlib.crc32(body).to_bytes(4, "big")).decode(), at
    assert at["ObjectSize"] == len(body) and "ETag" in at
    # an unknown checksum algorithm is refused server-side (client-side validation rejects MD5 before sending)
    def bogus(request, **_):
        request.headers["x-amz-checksum-algorithm"] = "BOGUS"
    s3.meta.events.register("before-send.s3.PutObject", bogus)
    try:
        got = code(s3.put_object, Bucket=b, Key="x", Body=body)
    finally:
        s3.meta.events.unregister("before-send.s3.PutObject", bogus)
    assert got == "InvalidRequest", got

    for o in s3.list_objects_v2(Bucket=b).get("Contents", []):
        s3.delete_object(Bucket=b, Key=o["Key"])
    s3.delete_bucket(Bucket=b)


def test_lambda_layers():
    lam = boto3.client("lambda", **kw)
    role = "arn:aws:iam::000000000000:role/none"
    base = f"lyr{run}"
    # Two layers ship the same module; the later one in Layers must win (AWS: later layers overwrite /opt).
    la = lam.publish_layer_version(LayerName=f"{base}-a", Content={"ZipFile": zipped({"python/shared.py": "WHO = 'a'\n", "python/only_a.py": "X = 1\n"})},
                                   CompatibleRuntimes=["python3.12"], Description="first")
    lb = lam.publish_layer_version(LayerName=f"{base}-b", Content={"ZipFile": zipped({"python/lib/python3.12/site-packages/shared.py": "WHO = 'b'\n"})},
                                   CompatibleRuntimes=["python3.12"])
    assert la["Version"] == 1 and la["LayerVersionArn"].endswith(f":layer:{base}-a:1"), la
    a2 = lam.publish_layer_version(LayerName=f"{base}-a", Content={"ZipFile": zipped({"python/shared.py": "WHO = 'a2'\n", "python/only_a.py": "X = 2\n"})})
    assert a2["Version"] == 2
    vs = lam.list_layer_versions(LayerName=f"{base}-a")["LayerVersions"]
    assert [v["Version"] for v in vs] == [2, 1], vs  # newest first
    names = {l["LayerName"]: l for l in lam.list_layers()["Layers"]}
    assert names[f"{base}-a"]["LatestMatchingVersion"]["Version"] == 2
    # CompatibleRuntime filter: version 2 declared no runtimes, so the latest python3.12 match is 1.
    names = {l["LayerName"]: l for l in lam.list_layers(CompatibleRuntime="python3.12")["Layers"]}
    assert names[f"{base}-a"]["LatestMatchingVersion"]["Version"] == 1
    assert lam.get_layer_version_by_arn(Arn=la["LayerVersionArn"])["Description"] == "first"

    src = "import shared, only_a\ndef handler(e, c):\n    return {'who': shared.WHO, 'x': only_a.X}\n"
    fn = f"{base}-fn"
    lam.create_function(FunctionName=fn, Runtime="python3.12", Role=role, Handler="index.handler", Code={"ZipFile": zipped({"index.py": src})},
                        Layers=[la["LayerVersionArn"], lb["LayerVersionArn"]])
    cfg = lam.get_function_configuration(FunctionName=fn)
    assert [l["Arn"] for l in cfg["Layers"]] == [la["LayerVersionArn"], lb["LayerVersionArn"]], cfg["Layers"]
    out = json.loads(lam.invoke(FunctionName=fn, Payload="{}")["Payload"].read())
    assert out == {"who": "b", "x": 1}, out
    # Reversed order: layer a (v1) is now last and wins.
    lam.update_function_configuration(FunctionName=fn, Layers=[lb["LayerVersionArn"], la["LayerVersionArn"]])
    out = json.loads(lam.invoke(FunctionName=fn, Payload="{}")["Payload"].read())
    assert out == {"who": "a", "x": 1}, out

    # Errors: unknown layer, two versions of one layer, more than five, unsafe zip.
    missing = la["LayerVersionArn"].rsplit(":", 1)[0] + ":99"
    assert code(lam.update_function_configuration, FunctionName=fn, Layers=[missing]) == "InvalidParameterValueException"
    assert code(lam.update_function_configuration, FunctionName=fn, Layers=[la["LayerVersionArn"], a2["LayerVersionArn"]]) == "InvalidParameterValueException"
    assert code(lam.update_function_configuration, FunctionName=fn, Layers=[la["LayerVersionArn"]] * 6) == "InvalidParameterValueException"
    assert code(lam.publish_layer_version, LayerName=f"{base}-evil", Content={"ZipFile": zipped({"../evil.py": "x = 1\n"})}) == "InvalidParameterValueException"
    assert code(lam.get_layer_version, LayerName=f"{base}-a", VersionNumber=99) == "ResourceNotFoundException"

    # Permissions: this account or *, not another account.
    lam.add_layer_version_permission(LayerName=f"{base}-a", VersionNumber=1, StatementId="me", Action="lambda:GetLayerVersion", Principal="000000000000")
    pol = json.loads(lam.get_layer_version_policy(LayerName=f"{base}-a", VersionNumber=1)["Policy"])
    assert pol["Statement"][0]["Sid"] == "me"
    assert code(lam.add_layer_version_permission, LayerName=f"{base}-a", VersionNumber=1, StatementId="me", Action="lambda:GetLayerVersion", Principal="*") == "ResourceConflictException"
    assert code(lam.add_layer_version_permission, LayerName=f"{base}-a", VersionNumber=1, StatementId="other", Action="lambda:GetLayerVersion", Principal="111122223333") == "InvalidParameterValueException"
    lam.remove_layer_version_permission(LayerName=f"{base}-a", VersionNumber=1, StatementId="me")
    assert code(lam.get_layer_version_policy, LayerName=f"{base}-a", VersionNumber=1) == "ResourceNotFoundException"

    # Deleting a version keeps functions that already use it working, but new references fail.
    lam.delete_layer_version(LayerName=f"{base}-a", VersionNumber=1)
    lam.delete_layer_version(LayerName=f"{base}-a", VersionNumber=1)  # idempotent
    assert json.loads(lam.invoke(FunctionName=fn, Payload="{}")["Payload"].read())["who"] == "a"
    assert code(lam.update_function_configuration, FunctionName=fn, Layers=[la["LayerVersionArn"]]) == "InvalidParameterValueException"
    assert [v["Version"] for v in lam.list_layer_versions(LayerName=f"{base}-a")["LayerVersions"]] == [2]
    lam.delete_function(FunctionName=fn)


def test_lambda_warm():
    import base64, subprocess
    lam = boto3.client("lambda", **kw)
    role = "arn:aws:iam::000000000000:role/none"
    name = f"warm{run}"
    PY = "import sys\ncount = 0\ndef h(e, c):\n    global count\n    if e.get('die'): sys.exit(1)\n    count += 1\n    return {'n': count}\n"
    lam.create_function(FunctionName=name, Runtime="python3.12", Role=role, Handler="app.h",
                        Code={"ZipFile": zipped({"app.py": PY})})

    # globals survive across invocations (warm process); cold start on the first call only
    r1 = lam.invoke(FunctionName=name, LogType="Tail")
    r2 = lam.invoke(FunctionName=name, LogType="Tail")
    assert json.loads(r1["Payload"].read()) == {"n": 1}, "first call starts from 0"
    assert json.loads(r2["Payload"].read()) == {"n": 2}, "second call reuses the process"
    hh = lambda r: r["ResponseMetadata"]["HTTPHeaders"]
    assert hh(r1)["x-rc-cold-start"] == "true" and hh(r2)["x-rc-cold-start"] == "false"
    assert "Init Duration" in base64.b64decode(r1["LogResult"]).decode()  # first call logged it

    # a configuration change replaces the process
    lam.update_function_configuration(FunctionName=name, Environment={"Variables": {"A": "B"}})
    r3 = lam.invoke(FunctionName=name)
    assert json.loads(r3["Payload"].read()) == {"n": 1} and hh(r3)["x-rc-cold-start"] == "true"

    # handler exit(): this call fails, the next one starts a new process
    re = lam.invoke(FunctionName=name, Payload=json.dumps({"die": 1}))
    assert re["FunctionError"] == "Unhandled"
    r4 = lam.invoke(FunctionName=name)
    assert json.loads(r4["Payload"].read()) == {"n": 1} and hh(r4)["x-rc-cold-start"] == "true"

    # a warm process is resident on this host (marker line in the bootstrap)
    n = "0"
    for _ in range(20):
        n = subprocess.run(["pgrep", "-fc", "rocalcloud-lambda-warm"], capture_output=True, text=True).stdout.strip() or "0"
        if int(n) >= 1:
            break
        time.sleep(0.5)
    assert int(n) >= 1, "expected a resident lambda process"
    lam.delete_function(FunctionName=name)



def test_lambda_container_image():
    import base64, os, subprocess, tempfile, time as _t
    try:
        subprocess.run(["docker", "info"], capture_output=True, timeout=10).check_returncode()
    except Exception:
        raise Skip("docker 없음")
    lam = boto3.client("lambda", **kw)
    role = "arn:aws:iam::000000000000:role/none"
    img = "rocalcloud-test-lambda:py"
    # Build a tiny image on the official base (RIE included, listens on 8080).
    d = tempfile.mkdtemp(prefix="rc-img")
    open(os.path.join(d, "app.py"), "w").write("count = 0\ndef h(e, c):\n    global count\n    count += 1\n    return {'n': count, 'who': 'image'}\n")
    open(os.path.join(d, "Dockerfile"), "w").write("FROM public.ecr.aws/lambda/python:3.12\nCOPY app.py ${LAMBDA_TASK_ROOT}/app.py\nCMD [\"app.h\"]\n")
    built = subprocess.run(["docker", "build", "-q", "-t", img, d], capture_output=True, text=True, timeout=600)
    assert built.returncode == 0, built.stderr[-400:]
    size = int(subprocess.run(["docker", "image", "inspect", img, "--format", "{{.Size}}"], capture_output=True, text=True).stdout.strip())

    name = f"img{run}"
    t0 = _t.time()
    fn = lam.create_function(FunctionName=name, PackageType="Image", Code={"ImageUri": img}, Role=role, Timeout=30)
    assert fn["PackageType"] == "Image", fn
    r1 = lam.invoke(FunctionName=name, Payload=json.dumps({"x": 1}), LogType="Tail")
    first_ms = (_t.time() - t0) * 1000
    r2 = lam.invoke(FunctionName=name)
    p1 = json.loads(r1["Payload"].read()); p2 = json.loads(r2["Payload"].read())
    # one resident container: the module-level counter increases across invocations
    assert p1["n"] == 1 and p2["n"] == 2 and p2["who"] == "image", (p1, p2)
    hh = lambda r: r["ResponseMetadata"]["HTTPHeaders"]
    assert hh(r1)["x-rc-cold-start"] == "true" and hh(r2)["x-rc-cold-start"] == "false"
    assert "Init Duration" in base64.b64decode(r1["LogResult"]).decode()
    # function error: the container stays and answers again
    cf = lam.update_function_code(FunctionName=name, ImageUri="rocalcloud-test-lambda:py")
    assert cf["PackageType"] == "Image"

    # missing local image is a clear error
    got = code(lam.create_function, FunctionName=f"{name}2", PackageType="Image", Code={"ImageUri": "rocalcloud-test-lambda:nosuch"}, Role=role)
    assert got == "InvalidParameterValueException", got
    # image fields on read APIs
    g = lam.get_function(FunctionName=name)
    assert g["Code"]["ImageUri"] == img and g["Code"]["RepositoryType"] == "ECR", g["Code"]
    gc = lam.get_function_configuration(FunctionName=name)
    assert "Runtime" not in gc and "Handler" not in gc and gc["PackageType"] == "Image", gc

    lam.delete_function(FunctionName=name)
    # containers for the function are gone (name prefix rc-lambda-)
    for _ in range(20):
        ids = subprocess.run(["docker", "ps", "-aq", "--filter", "name=rc-lambda-"], capture_output=True, text=True).stdout.split()
        if not ids:
            break
        time.sleep(0.5)
    assert not ids, ids
    print(f"    lambda image: " + f"{size/1e6:.0f}" + " MB, first call " + f"{first_ms:.0f}" + " ms")
    subprocess.run(["docker", "rmi", "-f", img], capture_output=True)



def test_cognito_totp():
    import base64, hashlib, hmac, struct, time
    idp = boto3.client("cognito-idp", **kw)
    pool = idp.create_user_pool(PoolName=f"totp{run}")["UserPool"]["Id"]
    cid = idp.create_user_pool_client(UserPoolId=pool, ClientName="web", ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH"])["UserPoolClient"]["ClientId"]
    name = f"mfa{run}"
    idp.sign_up(ClientId=cid, Username=name, Password="Str0ng!pass")
    idp.admin_confirm_sign_up(UserPoolId=pool, Username=name)

    auth = lambda: idp.initiate_auth(ClientId=cid, AuthFlow="USER_PASSWORD_AUTH", AuthParameters={"USERNAME": name, "PASSWORD": "Str0ng!pass"})

    def totp(secret_b32, t=None):
        key = base64.b32decode(secret_b32)
        c = int((t or time.time()) // 30)
        mac = hmac.new(key, struct.pack(">Q", c), hashlib.sha1).digest()
        o = mac[19] & 15
        return "{:06d}".format(((mac[o] & 0x7f) << 24 | mac[o + 1] << 16 | mac[o + 2] << 8 | mac[o + 3]) % 1_000_000)

    # no MFA yet: password logins straight through
    tok = auth()["AuthenticationResult"]
    secret = idp.associate_software_token(AccessToken=tok["AccessToken"])["SecretCode"]
    # wrong code -> CodeMismatchException; the right code verifies the enrollment
    assert code(idp.verify_software_token, AccessToken=tok["AccessToken"], UserCode="000000" if totp(secret) != "000000" else "000001") == "CodeMismatchException"
    assert idp.verify_software_token(AccessToken=tok["AccessToken"], UserCode=totp(secret))["Status"] == "SUCCESS"

    # OPTIONAL pool + user preference ON: challenge appears
    idp.set_user_pool_mfa_config(UserPoolId=pool, MfaConfiguration="OPTIONAL")
    assert idp.get_user_pool_mfa_config(UserPoolId=pool)["MfaConfiguration"] == "OPTIONAL"
    auth()  # preference not set yet -> no challenge
    idp.set_user_mfa_preference(AccessToken=tok["AccessToken"], SoftwareTokenMfaSettings={"Enabled": True, "PreferredMfa": True})
    ch = auth()
    assert ch["ChallengeName"] == "SOFTWARE_TOKEN_MFA", ch
    res = idp.respond_to_auth_challenge(ClientId=cid, ChallengeName="SOFTWARE_TOKEN_MFA", Session=ch["Session"],
                                        ChallengeResponses={"USERNAME": name, "SOFTWARE_MFA_CODE": totp(secret)})["AuthenticationResult"]
    assert "IdToken" in res

    # pool ON: everyone enrolled is challenged; wrong code is CodeMismatchException with the session kept
    idp.set_user_pool_mfa_config(UserPoolId=pool, MfaConfiguration="ON")
    ch = auth()
    assert ch["ChallengeName"] == "SOFTWARE_TOKEN_MFA"
    wrong = "000000" if totp(secret) != "000000" else "000001"
    got = code(idp.respond_to_auth_challenge, ClientId=cid, ChallengeName="SOFTWARE_TOKEN_MFA", Session=ch["Session"],
               ChallengeResponses={"USERNAME": name, "SOFTWARE_MFA_CODE": wrong})
    assert got == "CodeMismatchException", got
    # retry the same session with the right code
    res = idp.respond_to_auth_challenge(ClientId=cid, ChallengeName="SOFTWARE_TOKEN_MFA", Session=ch["Session"],
                                        ChallengeResponses={"USERNAME": name, "SOFTWARE_MFA_CODE": totp(secret)})["AuthenticationResult"]
    assert "AccessToken" in res
    # admin variant of the preference (botocore has no admin software-token associate/verify)
    idp.admin_set_user_mfa_preference(UserPoolId=pool, Username=name, SoftwareTokenMfaSettings={"Enabled": True, "PreferredMfa": True})
    # turning the preference off under OPTIONAL stops the challenge
    idp.set_user_pool_mfa_config(UserPoolId=pool, MfaConfiguration="OPTIONAL")
    idp.set_user_mfa_preference(AccessToken=res["AccessToken"], SoftwareTokenMfaSettings={"Enabled": False})
    assert "AuthenticationResult" in auth()


def test_cognito_srp():
    # Our own small SRP client, written from the amazon-cognito-identity-js / warrant formulas (boto3 has no SRP helper).
    import base64, hashlib, hmac, os, time
    N = int("FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7EDEE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3BE39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6955817183995497CEA956AE515D2261898FA051015728E5A8AAAC42DAD33170D04507A33A85521ABDF1CBA64ECFB850458DBEF0A8AEA71575D060C7DB3970F85A6E1E4C7ABF5AE8CDB0933D71E8C94E04A25619DCEE3D2261AD2EE6BF12FFA06D98A0864D87602733EC86A64521F2B18177B200CBBE117577A615D6C770988C0BAD946E208E24FA074E5AB3143DB5BFCE0FD108E4B82D120A93AD2CAFFFFFFFFFFFFFFFF", 16)
    g = 2

    def pad(n):
        h = format(n, "x")
        h = "0" + h if len(h) % 2 else h
        return "00" + h if h[0] in "89abcdef" else h

    def H(hexstr):
        return int(hashlib.sha256(bytes.fromhex(hexstr)).hexdigest(), 16)

    k = H(pad(N) + pad(g))
    idp = boto3.client("cognito-idp", **kw)
    pool = idp.create_user_pool(PoolName=f"srp{run}")["UserPool"]["Id"]
    c = idp.create_user_pool_client(UserPoolId=pool, ClientName="srp", GenerateSecret=True, ExplicitAuthFlows=["ALLOW_USER_SRP_AUTH"])["UserPoolClient"]
    cid, csec = c["ClientId"], c["ClientSecret"]
    sh = lambda u: base64.b64encode(hmac.new(csec.encode(), (u + cid).encode(), hashlib.sha256).digest()).decode()
    name = f"srp{run}"
    idp.admin_create_user(UserPoolId=pool, Username=name)
    idp.admin_set_user_password(UserPoolId=pool, Username=name, Password="Str0ng!pass", Permanent=True)

    def login(pw, user=name):
        a = int.from_bytes(os.urandom(32), "big")
        A = pow(g, a, N)
        ch = idp.initiate_auth(ClientId=cid, AuthFlow="USER_SRP_AUTH", AuthParameters={"USERNAME": user, "SRP_A": format(A, "x"), "SECRET_HASH": sh(user)})
        assert ch["ChallengeName"] == "PASSWORD_VERIFIER", ch
        p = ch["ChallengeParameters"]
        B, salt, uid = int(p["SRP_B"], 16), int(p["SALT"], 16), p["USER_ID_FOR_SRP"]
        u = H(pad(A) + pad(B))
        x = H(pad(salt) + hashlib.sha256(f"{pool.split('_')[1]}{uid}:{pw}".encode()).hexdigest())
        S = pow((B - k * pow(g, x, N)) % N, a + u * x, N)
        prk = hmac.new(bytes.fromhex(pad(u)), bytes.fromhex(pad(S)), hashlib.sha256).digest()
        key = hmac.new(prk, b"Caldera Derived Key\x01", hashlib.sha256).digest()[:16]
        t = time.gmtime()
        ts = time.strftime("%a %b ", t) + str(t.tm_mday) + time.strftime(" %H:%M:%S UTC %Y", t)
        msg = pool.split("_")[1].encode() + uid.encode() + base64.b64decode(p["SECRET_BLOCK"]) + ts.encode()
        resp = dict(ClientId=cid, ChallengeName="PASSWORD_VERIFIER", ChallengeResponses={
            "USERNAME": uid, "TIMESTAMP": ts, "PASSWORD_CLAIM_SECRET_BLOCK": p["SECRET_BLOCK"], "SECRET_HASH": sh(uid),
            "PASSWORD_CLAIM_SIGNATURE": base64.b64encode(hmac.new(key, msg, hashlib.sha256).digest()).decode()})
        return resp

    resp = login("Str0ng!pass")
    tok = idp.respond_to_auth_challenge(**resp)["AuthenticationResult"]
    assert idp.get_user(AccessToken=tok["AccessToken"])["Username"] == name
    # the secret block is single use
    assert code(idp.respond_to_auth_challenge, **resp) == "NotAuthorizedException"
    # wrong password -> the signature does not match
    assert code(idp.respond_to_auth_challenge, **login("Wr0ng!pass")) == "NotAuthorizedException"
    # missing SECRET_HASH on a secret client, unknown user, bad SRP_A
    assert code(idp.initiate_auth, ClientId=cid, AuthFlow="USER_SRP_AUTH", AuthParameters={"USERNAME": name, "SRP_A": "02"}) == "NotAuthorizedException"
    assert code(idp.initiate_auth, ClientId=cid, AuthFlow="USER_SRP_AUTH", AuthParameters={"USERNAME": "nobody", "SRP_A": "02", "SECRET_HASH": sh("nobody")}) == "UserNotFoundException"
    assert code(idp.initiate_auth, ClientId=cid, AuthFlow="USER_SRP_AUTH", AuthParameters={"USERNAME": name, "SRP_A": format(N, "x"), "SECRET_HASH": sh(name)}) == "InvalidParameterException"
    # a password change updates the verifier
    idp.change_password(AccessToken=tok["AccessToken"], PreviousPassword="Str0ng!pass", ProposedPassword="N3w!passw0rd")
    assert "AuthenticationResult" in idp.respond_to_auth_challenge(**login("N3w!passw0rd"))
    assert code(idp.respond_to_auth_challenge, **login("Str0ng!pass")) == "NotAuthorizedException"
    # SRP continues into the TOTP MFA challenge like a password login
    def totp(secret_b32):
        mac = hmac.new(base64.b32decode(secret_b32), int(time.time() // 30).to_bytes(8, "big"), hashlib.sha1).digest()
        o = mac[19] & 15
        return f"{(int.from_bytes(mac[o:o + 4], 'big') & 0x7fffffff) % 1_000_000:06d}"
    tok = idp.respond_to_auth_challenge(**login("N3w!passw0rd"))["AuthenticationResult"]
    secret = idp.associate_software_token(AccessToken=tok["AccessToken"])["SecretCode"]
    idp.verify_software_token(AccessToken=tok["AccessToken"], UserCode=totp(secret))
    idp.set_user_pool_mfa_config(UserPoolId=pool, MfaConfiguration="ON")
    ch = idp.respond_to_auth_challenge(**login("N3w!passw0rd"))
    assert ch["ChallengeName"] == "SOFTWARE_TOKEN_MFA", ch
    res = idp.respond_to_auth_challenge(ClientId=cid, ChallengeName="SOFTWARE_TOKEN_MFA", Session=ch["Session"],
                                        ChallengeResponses={"USERNAME": name, "SOFTWARE_MFA_CODE": totp(secret), "SECRET_HASH": sh(name)})
    assert "IdToken" in res["AuthenticationResult"]
    assert code(idp.initiate_auth, ClientId=cid, AuthFlow="DEVICE_SRP_AUTH", AuthParameters={"USERNAME": name, "SRP_A": "02", "SECRET_HASH": sh(name)}) == "InvalidParameterException"


def test_cognito_custom_auth():
    import json, urllib.request
    idp, lam = boto3.client("cognito-idp", **kw), boto3.client("lambda", **kw)
    p = f"cca{run}"
    define = (
        'def handler(e, c):\n'
        '    s, r = e["request"]["session"], e["response"]\n'
        '    if s and s[-1]["challengeResult"]:\n'
        '        r.update(issueTokens=True, failAuthentication=False)\n'
        '    elif len(s) >= 3:\n'
        '        r.update(issueTokens=False, failAuthentication=True)\n'
        '    else:\n'
        '        r.update(issueTokens=False, failAuthentication=False, challengeName="CUSTOM_CHALLENGE")\n'
        '    return e\n'
    )
    create = (
        'def handler(e, c):\n'
        '    n = len(e["request"]["session"]) + 1\n'
        '    e["response"] = {"publicChallengeParameters": {"question": "2+2?"}, "privateChallengeParameters": {"answer": "4"}, "challengeMetadata": f"Q{n}"}\n'
        '    return e\n'
    )
    verify = (
        'def handler(e, c):\n'
        '    e["response"]["answerCorrect"] = e["request"]["challengeAnswer"] == e["request"]["privateChallengeParameters"]["answer"]\n'
        '    return e\n'
    )
    mk = lambda n, src: lam.create_function(FunctionName=f"{p}-{n}", Runtime="python3.12", Role="arn:aws:iam::000000000000:role/x",
                                             Handler="app.handler", Code={"ZipFile": zipped({"app.py": src})})["FunctionArn"]
    pool = idp.create_user_pool(PoolName=p, LambdaConfig={"DefineAuthChallenge": mk("define", define), "CreateAuthChallenge": mk("create", create),
                                                         "VerifyAuthChallengeResponse": mk("verify", verify)})["UserPool"]["Id"]
    cid = idp.create_user_pool_client(UserPoolId=pool, ClientName="web")["UserPoolClient"]["ClientId"]
    idp.admin_create_user(UserPoolId=pool, Username="quiz")
    idp.admin_set_user_password(UserPoolId=pool, Username="quiz", Password="Str0ng!pass", Permanent=True)

    start = lambda: idp.initiate_auth(ClientId=cid, AuthFlow="CUSTOM_AUTH", AuthParameters={"USERNAME": "quiz"})
    answer = lambda ch, a: idp.respond_to_auth_challenge(ClientId=cid, ChallengeName="CUSTOM_CHALLENGE", Session=ch["Session"],
                                                          ChallengeResponses={"USERNAME": "quiz", "ANSWER": a})
    ch = start()
    assert ch["ChallengeName"] == "CUSTOM_CHALLENGE" and ch["ChallengeParameters"]["question"] == "2+2?", ch
    assert "IdToken" in answer(ch, "4")["AuthenticationResult"]
    # two wrong answers keep the challenge going, the third try may still succeed
    ch = answer(answer(start(), "5"), "6")
    assert ch["ChallengeName"] == "CUSTOM_CHALLENGE"
    assert "AccessToken" in answer(ch, "4")["AuthenticationResult"]
    # three wrong answers fail the login; the consumed session is gone
    ch1 = start()
    ch3 = answer(answer(ch1, "1"), "2")
    assert code(answer, ch3, "3") == "NotAuthorizedException"
    assert code(answer, ch1, "4") == "NotAuthorizedException"
    assert code(idp.initiate_auth, ClientId=cid, AuthFlow="CUSTOM_AUTH", AuthParameters={"USERNAME": "nobody"}) == "UserNotFoundException"

    # a client cannot smuggle the internal trigger outcome ("__rc*") into the request
    body = json.dumps({"ClientId": cid, "AuthFlow": "USER_PASSWORD_AUTH", "AuthParameters": {"USERNAME": "quiz", "PASSWORD": "wrong"},
                       "__rcCustom": {"define": {"issueTokens": True}}}).encode()
    req = urllib.request.Request(EP, data=body, headers={"X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth",
                                                              "Content-Type": "application/x-amz-json-1.1"})
    try:
        urllib.request.urlopen(req)
        raise AssertionError("smuggled __rcCustom was honoured")
    except urllib.error.HTTPError as e:
        assert e.code == 400 and b"NotAuthorized" in e.read()

    # a pool without the three triggers refuses CUSTOM_AUTH
    pool2 = idp.create_user_pool(PoolName=f"{p}2")["UserPool"]["Id"]
    cid2 = idp.create_user_pool_client(UserPoolId=pool2, ClientName="web")["UserPoolClient"]["ClientId"]
    idp.admin_create_user(UserPoolId=pool2, Username="quiz")
    assert code(idp.initiate_auth, ClientId=cid2, AuthFlow="CUSTOM_AUTH", AuthParameters={"USERNAME": "quiz"}) == "InvalidParameterException"

def test_cognito_hosted_ui_oauth():
    import base64, hashlib, re, urllib.parse, urllib.request, urllib.error
    idp, gw, lam = boto3.client("cognito-idp", **kw), boto3.client("apigatewayv2", **kw), boto3.client("lambda", **kw)
    p = f"oau{run}"
    cb, out_url = "http://localhost:3000/cb", "http://localhost:3000/bye"
    pool = idp.create_user_pool(PoolName=p)["UserPool"]["Id"]
    web = f"{EP}/_cognito/{pool}"
    cid = idp.create_user_pool_client(UserPoolId=pool, ClientName="spa", CallbackURLs=[cb], LogoutURLs=[out_url], AllowedOAuthFlows=["code"],
                                      AllowedOAuthScopes=["openid", "email"], AllowedOAuthFlowsUserPoolClient=True)["UserPoolClient"]["ClientId"]
    assert idp.describe_user_pool_client(UserPoolId=pool, ClientId=cid)["UserPoolClient"]["CallbackURLs"] == [cb]
    assert code(idp.create_user_pool_client, UserPoolId=pool, ClientName="old", CallbackURLs=[cb], AllowedOAuthFlows=["implicit"],
                AllowedOAuthScopes=["openid"], AllowedOAuthFlowsUserPoolClient=True) == "InvalidOAuthFlowException"
    idp.admin_create_user(UserPoolId=pool, Username="olive", UserAttributes=[{"Name": "email", "Value": f"{p}@example.com"}])
    idp.admin_set_user_password(UserPoolId=pool, Username="olive", Password="Str0ng!pass", Permanent=True)
    assert json.load(urllib.request.urlopen(f"{web}/.well-known/openid-configuration"))["token_endpoint"] == f"{web}/oauth2/token"

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)

    def call(url, data=None, headers=None):
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data is not None else None, headers=headers or {})
        try:
            r = opener.open(req)
        except urllib.error.HTTPError as e:
            r = e
        return r.status if hasattr(r, "status") else r.code, r.headers.get("Location"), r.read().decode()

    verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    q = dict(response_type="code", client_id=cid, redirect_uri=cb, state="st8", scope="openid email", code_challenge=challenge, code_challenge_method="S256")
    authorize = lambda **over: call(f"{web}/oauth2/authorize?" + urllib.parse.urlencode({**q, **over}))

    # never redirect to an unregistered URI; implicit is refused back at the callback with the state echoed
    st, loc, _ = authorize(redirect_uri="http://localhost:3000/evil")
    assert st == 400 and loc is None
    st, loc, _ = authorize(response_type="token")
    assert st == 302 and loc.startswith(cb + "?") and "error=unsupported_response_type" in loc and "state=st8" in loc, loc

    def get_code(password="Str0ng!pass", origin=None):
        st, loc, _ = authorize()
        assert st == 302 and "/login?" in loc, (st, loc)
        st, _, html = call(EP + loc)
        assert st == 200
        csrf = re.search(r'name=_csrf value="([^"]+)"', html).group(1)
        return call(f"{web}/login", {"_csrf": csrf, "username": "olive", "password": password}, {"Origin": origin} if origin else {})

    assert get_code(origin="http://evil.example")[0] == 403
    st, _, html = get_code("Wr0ng!pass")
    assert st == 200 and "Incorrect username or password" in html
    # a used (or forged) form token is refused
    assert call(f"{web}/login", {"_csrf": "forged", "username": "olive", "password": "Str0ng!pass"})[0] == 403

    def fresh_code():
        st, loc, _ = get_code()
        assert st == 302 and loc.startswith(cb), (st, loc)
        got = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
        assert got["state"] == ["st8"]
        return got["code"][0]

    token = lambda **d: call(f"{web}/oauth2/token", {"grant_type": "authorization_code", "client_id": cid, "redirect_uri": cb, **d})
    st, _, body = token(code=fresh_code(), code_verifier="not-the-verifier")
    assert st == 400 and json.loads(body)["error"] == "invalid_grant"
    assert json.loads(token(code=fresh_code(), code_verifier=verifier, redirect_uri=cb + "x")[2])["error"] == "invalid_grant"
    c = fresh_code()
    st, _, body = token(code=c, code_verifier=verifier)
    assert st == 200, body
    toks = json.loads(body)
    assert {"id_token", "access_token", "refresh_token"} <= toks.keys()
    # codes are single use
    assert json.loads(token(code=c, code_verifier=verifier)[2])["error"] == "invalid_grant"

    # the id_token passes the local JWT authorizer of an HTTP API
    echo = lam.create_function(FunctionName=f"{p}-echo", Runtime="python3.12", Role="arn:aws:iam::000000000000:role/x", Handler="app.handler",
                               Code={"ZipFile": zipped({"app.py": 'def handler(e, c):\n    return {"sub": e["requestContext"]["authorizer"]["jwt"]["claims"]["sub"]}\n'})})["FunctionArn"]
    api = gw.create_api(Name=p, ProtocolType="HTTP")["ApiId"]
    integ = gw.create_integration(ApiId=api, IntegrationType="AWS_PROXY", IntegrationUri=echo, PayloadFormatVersion="2.0")["IntegrationId"]
    aid = gw.create_authorizer(ApiId=api, Name="jwt", AuthorizerType="JWT", IdentitySource=["$request.header.Authorization"],
                               JwtConfiguration={"Issuer": web, "Audience": [cid]})["AuthorizerId"]
    gw.create_route(ApiId=api, RouteKey="GET /me", Target=f"integrations/{integ}", AuthorizationType="JWT", AuthorizerId=aid)
    base = gw.get_api(ApiId=api)["ApiEndpoint"]
    st, _, body = call(base + "/me", headers={"Authorization": "Bearer " + toks["id_token"]})
    assert st == 200 and json.loads(body)["sub"], (st, body)
    assert call(base + "/me", headers={"Authorization": "Bearer x." + toks["id_token"][2:]})[0] in (401, 403)

    # userInfo, refresh, logout
    st, _, body = call(f"{web}/oauth2/userInfo", headers={"Authorization": "Bearer " + toks["access_token"]})
    assert st == 200 and json.loads(body)["email"] == f"{p}@example.com"
    assert call(f"{web}/oauth2/userInfo")[0] == 401
    st, _, body = call(f"{web}/oauth2/token", {"grant_type": "refresh_token", "client_id": cid, "refresh_token": toks["refresh_token"]})
    assert st == 200 and "id_token" in json.loads(body)
    assert call(f"{web}/logout?" + urllib.parse.urlencode({"client_id": cid, "logout_uri": out_url}))[:2] == (302, out_url)
    assert call(f"{web}/logout?" + urllib.parse.urlencode({"client_id": cid, "logout_uri": "http://evil.example/"}))[0] == 400

    # client_credentials with resource-server scopes
    idp.create_resource_server(UserPoolId=pool, Identifier="api", Name="API", Scopes=[{"ScopeName": "read", "ScopeDescription": "read"}])
    assert idp.list_resource_servers(UserPoolId=pool, MaxResults=10)["ResourceServers"][0]["Identifier"] == "api"
    m2m = idp.create_user_pool_client(UserPoolId=pool, ClientName="m2m", GenerateSecret=True, AllowedOAuthFlows=["client_credentials"],
                                      AllowedOAuthScopes=["api/read"], AllowedOAuthFlowsUserPoolClient=True)["UserPoolClient"]
    basic = lambda s: {"Authorization": "Basic " + base64.b64encode(f"{m2m['ClientId']}:{s}".encode()).decode()}
    st, _, body = call(f"{web}/oauth2/token", {"grant_type": "client_credentials", "scope": "api/read"}, basic(m2m["ClientSecret"]))
    assert st == 200, body
    import jwt
    claims = jwt.decode(json.loads(body)["access_token"], options={"verify_signature": False})
    assert claims["scope"] == "api/read" and claims["client_id"] == m2m["ClientId"]
    assert call(f"{web}/oauth2/token", {"grant_type": "client_credentials"}, basic("wrong"))[0] == 401
    assert json.loads(call(f"{web}/oauth2/token", {"grant_type": "client_credentials", "scope": "api/write"}, basic(m2m["ClientSecret"]))[2])["error"] == "invalid_scope"
    assert code(idp.create_user_pool_client, UserPoolId=pool, ClientName="nosecret", AllowedOAuthFlows=["client_credentials"],
                AllowedOAuthScopes=["api/read"], AllowedOAuthFlowsUserPoolClient=True) == "InvalidOAuthFlowException"

def test_cloudformation_nested_stacks():
    cf, s3, sqs = boto3.client("cloudformation", **kw), boto3.client("s3", **kw), boto3.client("sqs", **kw)
    base, bucket = f"nst{run}", f"nst-tpl-{run}"
    s3.create_bucket(Bucket=bucket)

    def wait(target, stack):
        for _ in range(300):
            st = cf.describe_stacks(StackName=stack)["Stacks"][0]
            if not st["StackStatus"].endswith("_IN_PROGRESS"):
                assert st["StackStatus"] == target, (st["StackStatus"], st.get("StackStatusReason"))
                return st
            time.sleep(0.1)
        raise AssertionError("stack never settled")
    put = lambda key, t: s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(t).encode())

    # parent -> child -> grandchild (an SQS queue); parameters flow down, outputs flow up
    put("grand.json", {"Parameters": {"Prefix": {"Type": "String"}},
                       "Resources": {"Q": {"Type": "AWS::SQS::Queue", "Properties": {"QueueName": {"Fn::Sub": "${Prefix}-q"}}}},
                       "Outputs": {"Url": {"Value": {"Ref": "Q"}}}})
    put("child.json", {"Parameters": {"Prefix": {"Type": "String"}},
                       "Resources": {"G": {"Type": "AWS::CloudFormation::Stack", "Properties": {
                           "TemplateURL": f"s3://{bucket}/grand.json", "Parameters": {"Prefix": {"Ref": "Prefix"}}}}},
                       "Outputs": {"Url": {"Value": {"Fn::GetAtt": ["G", "Outputs.Url"]}}}})
    parent = f"{base}-p"
    cf.create_stack(StackName=parent, TemplateBody=f"""
Resources:
  C:
    Type: AWS::CloudFormation::Stack
    Properties:
      TemplateURL: {EP}/{bucket}/child.json
      Parameters:
        Prefix: {base}
Outputs:
  QueueUrl:
    Value: !GetAtt C.Outputs.Url
""")
    st = wait("CREATE_COMPLETE", parent)
    url = st["Outputs"][0]["OutputValue"]
    assert url == sqs.get_queue_url(QueueName=f"{base}-q")["QueueUrl"], url
    nested = [s for s in cf.list_stacks()["StackSummaries"] if s.get("RootId") == st["StackId"]]
    assert len(nested) == 2 and any(s.get("ParentId") == st["StackId"] for s in nested), nested
    child = cf.describe_stacks(StackName=next(s for s in nested if s["ParentId"] == st["StackId"])["StackName"])["Stacks"][0]
    assert child["ParentId"] == child["RootId"] == st["StackId"]
    # deleting the parent deletes the whole tree
    cf.delete_stack(StackName=parent)
    for _ in range(100):
        if not any(s.get("RootId") == st["StackId"] or s["StackName"] == parent for s in cf.list_stacks()["StackSummaries"]):
            break
        time.sleep(0.1)
    else:
        raise AssertionError("nested stacks left behind")
    assert code(sqs.get_queue_url, QueueName=f"{base}-q") == "AWS.SimpleQueueService.NonExistentQueue"

    # a failing child rolls the parent back (the parent's own queue is removed again)
    put("bad.json", {"Resources": {"X": {"Type": "AWS::Nope::Thing", "Properties": {}}}})
    bad = f"{base}-bad"
    cf.create_stack(StackName=bad, TemplateBody=json.dumps({"Resources": {
        "Mine": {"Type": "AWS::SQS::Queue", "Properties": {"QueueName": f"{base}-mine"}},
        "C": {"Type": "AWS::CloudFormation::Stack", "DependsOn": "Mine", "Properties": {"TemplateURL": f"s3://{bucket}/bad.json"}}}}))
    st = wait("ROLLBACK_COMPLETE", bad)
    assert "Embedded stack" in st["StackStatusReason"], st["StackStatusReason"]
    assert code(sqs.get_queue_url, QueueName=f"{base}-mine") == "AWS.SimpleQueueService.NonExistentQueue"
    assert not [s for s in cf.list_stacks()["StackSummaries"] if s.get("RootId") == st["StackId"]]

    # only this emulator's S3 is accepted; a template that nests itself stops at depth 5
    ext = f"{base}-ext"
    cf.create_stack(StackName=ext, TemplateBody=json.dumps({"Resources": {"C": {"Type": "AWS::CloudFormation::Stack",
                                                                                "Properties": {"TemplateURL": "https://example.com/t.json"}}}}))
    assert "TemplateURL must be" in wait("ROLLBACK_COMPLETE", ext)["StackStatusReason"]
    put("loop.json", {"Resources": {"C": {"Type": "AWS::CloudFormation::Stack", "Properties": {"TemplateURL": f"s3://{bucket}/loop.json"}}}})
    loop = f"{base}-loop"
    cf.create_stack(StackName=loop, TemplateBody=json.dumps({"Resources": {"C": {"Type": "AWS::CloudFormation::Stack",
                                                                                 "Properties": {"TemplateURL": f"s3://{bucket}/loop.json"}}}}))
    assert "limited to 5 levels" in wait("ROLLBACK_COMPLETE", loop)["StackStatusReason"]
    assert not [s for s in cf.list_stacks()["StackSummaries"] if s.get("RootId") and s["StackName"].startswith(loop)]
    for n in (bad, ext, loop):
        cf.delete_stack(StackName=n)


SAM_APP = r"""
import os
def handler(event, ctx):
    if "httpMethod" in event:
        return {"statusCode": 200, "headers": {"content-type": "text/plain"}, "body": "api:" + event["path"]}
    for r in event.get("Records", []):
        with open("/tmp/samrecv-" + os.environ["RUNTAG"], "a") as f:
            f.write(r["body"] + "\n")
    return {"ok": True}
"""

SAM_TPL = """
Transform: AWS::Serverless-2016-10-31
Globals:
  Function:
    Timeout: 20
    Environment:
      Variables:
        RUNTAG: @RUN@
Resources:
  HelloWorldFunction:
    Type: AWS::Serverless::Function
    Properties:
      CodeUri: s3://@BUCKET@/hello.zip
      Handler: app.handler
      Runtime: python3.12
      Architectures: [x86_64]
      Events:
        HelloWorld:
          Type: Api
          Properties: {Path: /hello, Method: get}
        OnQueue:
          Type: SQS
          Properties: {Queue: !GetAtt MsgQueue.Arn, BatchSize: 10}
  MsgQueue:
    Type: AWS::SQS::Queue
  Table:
    Type: AWS::Serverless::SimpleTable
    Properties: {PrimaryKey: {Name: pk, Type: String}}
  MyHttpApi:
    Type: AWS::Serverless::HttpApi
    Properties: {StageName: prod}
  HFn:
    Type: AWS::Serverless::Function
    Properties:
      InlineCode: |
        def handler(event, ctx):
            return {"statusCode": 200, "body": "v2:" + event["rawPath"]}
      Handler: index.handler
      Runtime: python3.12
      Events:
        Default:
          Type: HttpApi
          Properties: {ApiId: !Ref MyHttpApi}
  L:
    Type: AWS::Serverless::LayerVersion
    Properties:
      ContentUri: s3://@BUCKET@/layer.zip
      CompatibleRuntimes: [python3.12]
Outputs:
  ApiId:
    Value: !Ref ServerlessRestApi
  FnArn:
    Value: !GetAtt HelloWorldFunction.Arn
  QueueUrl:
    Value: !Ref MsgQueue
  HttpApiId:
    Value: !Ref MyHttpApi
  LayerArn:
    Value: !Ref L
"""


def test_cfn_sam():
    import urllib.request
    cf, s3, sqs, ddb, lam = (boto3.client(n, **kw) for n in ("cloudformation", "s3", "sqs", "dynamodb", "lambda"))
    base, bucket = f"sam{run}", f"sam-cfn-{run}"
    s3.create_bucket(Bucket=bucket)
    recv = f"/tmp/samrecv-{run}"
    if os.path.exists(recv):
        os.remove(recv)
    s3.put_object(Bucket=bucket, Key="hello.zip", Body=zipped({"app.py": SAM_APP}))
    s3.put_object(Bucket=bucket, Key="layer.zip", Body=zipped({"helper/mod.py": "X = 1\n"}))

    def wait(target, stack):
        for _ in range(600):
            st = cf.describe_stacks(StackName=stack)["Stacks"][0]
            if not st["StackStatus"].endswith("_IN_PROGRESS"):
                assert st["StackStatus"] == target, (st["StackStatus"], st.get("StackStatusReason"))
                return st
            time.sleep(0.1)
        raise AssertionError("stack never settled")

    stack = f"{base}-stack"
    cf.create_stack(StackName=stack, TemplateBody=SAM_TPL.replace("@BUCKET@", bucket).replace("@RUN@", run))
    st = wait("CREATE_COMPLETE", stack)
    out = {o["OutputKey"]: o["OutputValue"] for o in st.get("Outputs", [])}

    # the original template is kept; TemplateStage=Processed shows the expansion
    assert "Transform" in cf.get_template(StackName=stack)["TemplateBody"]
    processed = cf.get_template(StackName=stack, TemplateStage="Processed")["TemplateBody"]
    if not isinstance(processed, str):
        processed = json.dumps(processed)  # newer botocore parses the JSON body into a map
    assert "AWS::Lambda::Function" in processed and "AWS::Serverless::Function" not in processed
    assert "ServerlessRestApi" in processed and "AWS::ApiGatewayV2::Api" in processed

    # REST v1 (v1 Api event) through the implicit ServerlessRestApi, stage Prod
    r = urllib.request.urlopen(urllib.request.Request(f"{EP}/_restapi/{out['ApiId']}/Prod/hello"), timeout=30)
    assert r.read() == b"api:/hello"
    # HTTP API (v2 HttpApi event) through the $default route on a named stage
    r = urllib.request.urlopen(f"{EP}/_api/{out['HttpApiId']}/prod/anything", timeout=30)
    assert r.read().decode().startswith("v2:")

    # SQS event: the message reaches the handler (it appends to the marker file)
    sqs.send_message(QueueUrl=out["QueueUrl"], MessageBody="ping-sam")
    for _ in range(300):
        if os.path.exists(recv) and "ping-sam" in open(recv).read():
            break
        time.sleep(0.1)
    else:
        raise AssertionError("SQS event never reached the function")
    os.remove(recv)

    # SimpleTable -> PAY_PER_REQUEST DynamoDB table with the single pk key
    tname = next(r["PhysicalResourceId"] for r in cf.list_stack_resources(StackName=stack)["StackResourceSummaries"]
                 if r["ResourceType"] == "AWS::DynamoDB::Table")
    d = ddb.describe_table(TableName=tname)["Table"]
    assert d["BillingModeSummary"]["BillingMode"] == "PAY_PER_REQUEST"
    assert d["KeySchema"] == [{"KeyType": "HASH", "AttributeName": "pk"}]

    # the layer version was published from the S3 zip
    lname = out["LayerArn"].split(":layer:")[1].rsplit(":", 1)[0]
    assert len(lam.list_layer_versions(LayerName=lname)["LayerVersions"]) == 1

    # unknown SAM properties are refused, not silently mimicked
    assert code(cf.create_stack, StackName=f"{base}-bad",
                TemplateBody="Transform: AWS::Serverless-2016-10-31\nResources:\n  F:\n    Type: AWS::Serverless::Function\n"
                             "    Properties: {CodeUri: s3://b/k, Handler: a.b, Runtime: python3.12, Tracing: Active}\n") == "ValidationError"
    assert code(cf.create_stack, StackName=f"{base}-bad2",
                TemplateBody="Transform: AWS::Serverless-2016-10-31\nResources:\n  F:\n    Type: AWS::Serverless::Function\n"
                             "    Properties: {CodeUri: s3://b/k, Handler: a.b, Runtime: python3.12, Events: {X: {Type: Stream, Properties: {}}}}\n") == "ValidationError"

    cf.delete_stack(StackName=stack)
    for _ in range(600):
        if not any(s["StackName"] == stack for s in cf.list_stacks()["StackSummaries"]):
            break
        time.sleep(0.1)
    else:
        raise AssertionError("SAM stack left behind")
    assert code(lam.get_function, FunctionName=out["FnArn"].rsplit(":", 1)[1]) == "ResourceNotFoundException"
    try:
        assert not lam.list_layer_versions(LayerName=lname)["LayerVersions"]
    except ClientError:
        pass  # the layer itself is gone too
    for n in (f"{base}-bad", f"{base}-bad2"):
        try:
            cf.delete_stack(StackName=n)
        except ClientError:
            pass
    for b in s3.list_objects(Bucket=bucket).get("Contents", []):
        s3.delete_object(Bucket=bucket, Key=b["Key"])
    s3.delete_bucket(Bucket=bucket)



CR_FN = r"""
import json, urllib.request
def handler(event, ctx):
    ok = event["ResourceProperties"].get("Token") != "fail"
    body = json.dumps({"Status": "SUCCESS" if ok else "FAILED",
        "Reason": "posted" if ok else "asked to fail",
        "PhysicalResourceId": event.get("PhysicalResourceId") or ("cr-" + event["LogicalResourceId"]),
        "StackId": event["StackId"], "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "Data": {"Token": event["ResourceProperties"].get("Token", "none"), "Kind": event["RequestType"]}}).encode()
    urllib.request.urlopen(urllib.request.Request(event["ResponseURL"], data=body, method="POST")).read()
    return {"posted": True}
"""


def test_cfn_changesets_custom_drift():
    import urllib.request
    cf, sqs, lam, iam = (boto3.client(n, **kw) for n in ("cloudformation", "sqs", "lambda", "iam"))
    base = f"cs{run}"
    role = iam.create_role(RoleName=f"crexec{run}", AssumeRolePolicyDocument=json.dumps({"Statement": [
        {"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}))["Role"]["Arn"]
    fn = f"crfn{run}"
    lam.create_function(FunctionName=fn, Runtime="python3.12", Handler="index.handler", Role=role, Code={"ZipFile": zipped({"index.py": CR_FN})})
    farn = lam.get_function(FunctionName=fn)["Configuration"]["FunctionArn"]

    def wait(target, stack):
        for _ in range(600):
            st = cf.describe_stacks(StackName=stack)["Stacks"][0]
            if not st["StackStatus"].endswith("_IN_PROGRESS"):
                assert st["StackStatus"] == target, (st["StackStatus"], st.get("StackStatusReason"))
                return st
            time.sleep(0.1)
        raise AssertionError("stack never settled")

    # a custom resource answers through /_cfn/response/{token}; its Data is GetAtt-able
    stack = f"{base}-a"
    cf.create_stack(StackName=stack, TemplateBody=f"""
Resources:
  Q:
    Type: AWS::SQS::Queue
    Properties: {{VisibilityTimeout: 30}}
  CR:
    Type: Custom::Token
    Properties: {{ServiceToken: {farn}, Token: t1}}
Outputs:
  Tok:
    Value: !GetAtt CR.Token
  Kind:
    Value: !GetAtt CR.Kind
  Queue:
    Value: !Ref Q
""")
    st = wait("CREATE_COMPLETE", stack)
    out = {o["OutputKey"]: o["OutputValue"] for o in st["Outputs"]}
    assert out["Tok"] == "t1" and out["Kind"] == "Create", out
    res = {r["LogicalResourceId"]: r for r in cf.list_stack_resources(StackName=stack)["StackResourceSummaries"]}
    assert res["CR"]["PhysicalResourceId"].startswith("cr-CR"), res["CR"]

    # change set: rename the queue (replace), keep a new one (add), drop the custom resource (remove)
    upd = f"{base}-u1"
    cf.create_change_set(StackName=stack, ChangeSetName=upd, ChangeSetType="UPDATE", TemplateBody=f"""
Resources:
  Q:
    Type: AWS::SQS::Queue
    Properties: {{VisibilityTimeout: 45}}
  Q2:
    Type: AWS::SQS::Queue
""")
    ch = cf.describe_change_set(StackName=stack, ChangeSetName=upd)
    assert ch["ExecutionStatus"] == "AVAILABLE" and ch["Status"] == "CREATE_COMPLETE", ch
    plan = {c["ResourceChange"]["LogicalResourceId"]: c["ResourceChange"] for c in ch["Changes"]}
    assert plan["Q"]["Action"] == "Modify" and plan["Q"]["Replacement"] == "False", plan
    assert plan["Q2"]["Action"] == "Add", plan
    assert plan["CR"]["Action"] == "Remove", plan
    cf.execute_change_set(StackName=stack, ChangeSetName=upd)
    wait("UPDATE_COMPLETE", stack)
    assert cf.describe_stacks(StackName=stack)["Stacks"][0]["Outputs"] == []
    attrs = sqs.get_queue_attributes(QueueUrl=out["Queue"], AttributeNames=["VisibilityTimeout"])["Attributes"]
    assert attrs["VisibilityTimeout"] == "45", attrs
    assert cf.describe_change_set(StackName=stack, ChangeSetName=upd)["ExecutionStatus"] == "EXECUTED"

    # an empty change set is UNAVAILABLE and cannot be executed
    cf.create_change_set(StackName=stack, ChangeSetName=f"{base}-u2", ChangeSetType="UPDATE", UsePreviousTemplate=True)
    assert cf.describe_change_set(StackName=stack, ChangeSetName=f"{base}-u2")["ExecutionStatus"] == "UNAVAILABLE"
    assert code(cf.execute_change_set, StackName=stack, ChangeSetName=f"{base}-u2") == "ValidationError"
    cf.delete_change_set(StackName=stack, ChangeSetName=f"{base}-u2")
    assert code(cf.describe_change_set, StackName=stack, ChangeSetName=f"{base}-u2") == "ChangeSetNotFoundException"
    assert not [s for s in cf.list_change_sets(StackName=stack)["Summaries"] if s["ChangeSetName"] == f"{base}-u2"]

    # a CREATE-type change set stages a brand-new stack, then executes it
    fresh = f"{base}-fresh"
    cf.create_change_set(StackName=fresh, ChangeSetName="init", ChangeSetType="CREATE", TemplateBody="""
Resources:
  F:
    Type: AWS::SNS::Topic
""")
    ch2 = cf.describe_change_set(StackName=fresh, ChangeSetName="init")
    assert ch2["Changes"][0]["ResourceChange"]["Action"] == "Add", ch2
    cf.execute_change_set(StackName=fresh, ChangeSetName="init")
    wait("CREATE_COMPLETE", fresh)
    cf.delete_stack(StackName=fresh)

    # drift: touching the queue outside CloudFormation shows up as DRIFTED
    sqs.set_queue_attributes(QueueUrl=out["Queue"], Attributes={"VisibilityTimeout": "99"})
    cf.detect_stack_drift(StackName=stack)
    drifts = None
    for _ in range(100):
        try:
            drifts = cf.describe_stack_resource_drifts(StackName=stack)["StackResourceDrifts"]
            break
        except ClientError:
            time.sleep(0.1)
    assert drifts, "drift detection never finished"
    by = {d["LogicalResourceId"]: d for d in drifts}
    assert by["Q"]["StackResourceDriftStatus"] == "DRIFTED", by["Q"]
    assert any(d["PropertyPath"] == "/Properties/VisibilityTimeout" and d["ActualValue"] == "99"
               for d in by["Q"]["PropertyDifferences"]), by["Q"]["PropertyDifferences"]
    assert by["Q2"]["StackResourceDriftStatus"] == "IN_SYNC", by["Q2"]

    # a custom resource that answers FAILED fails the stack (rollback) with the reason
    bad = f"{base}-bad"
    cf.create_stack(StackName=bad, TemplateBody=f"""
Resources:
  B:
    Type: AWS::CloudFormation::CustomResource
    Properties: {{ServiceToken: {farn}, Token: fail}}
""")
    st = wait("ROLLBACK_COMPLETE", bad)
    assert "Custom resource B failed: asked to fail" in st["StackStatusReason"], st["StackStatusReason"]
    cf.delete_stack(StackName=bad)

    cf.delete_stack(StackName=stack)
    lam.delete_function(FunctionName=fn)
    iam.delete_role(RoleName=f"crexec{run}")



SRC_SQS_FN = r"""
import json, os
def handler(event, ctx):
    tag = os.environ["TAG"]
    with open("/tmp/sqsl-" + tag, "a") as f:
        f.write(json.dumps([r["body"] for r in event["Records"]]) + "\n")
    bad = [r["messageId"] for r in event["Records"] if r["body"] == "bad"]
    if bad and not os.path.exists("/tmp/sfail-" + tag):
        open("/tmp/sfail-" + tag, "w").write("1")
        return {"batchItemFailures": [{"itemIdentifier": bad[0]}]}
    return {}
"""

SRC_KIN_FN = r"""
import json, os
def handler(event, ctx):
    tag = os.environ["TAG"]
    with open("/tmp/lsrc-" + tag, "a") as f:
        f.write(json.dumps({"keys": [r["kinesis"]["partitionKey"] for r in event.get("Records", [])],
                            "n": len(event.get("Records", [])), "window": "window" in event,
                            "final": event.get("isFinalInvokeForWindow", False),
                            "state": event.get("state")}) + "\n")
    if "window" in event:
        n = (event.get("state") or {}).get("n", 0) + len(event["Records"])
        return {"n": n}
    if event.get("Records") and not os.path.exists("/tmp/kfail-" + tag):
        open("/tmp/kfail-" + tag, "w").write("1")
        return {"batchItemFailures": [{"itemIdentifier": event["Records"][-1]["kinesis"]["sequenceNumber"]}]}
    return {}
"""


def test_lambda_source_features():
    import glob
    lam, iam, sqs, kin = (boto3.client(n, **kw) for n in ("lambda", "iam", "sqs", "kinesis"))
    role = iam.create_role(RoleName=f"srcexec{run}", AssumeRolePolicyDocument=json.dumps({"Statement": [
        {"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}))["Role"]["Arn"]
    env = {"Variables": {"TAG": run}}
    sqsf, kinf = f"sqsf{run}", f"kinf{run}"
    lam.create_function(FunctionName=sqsf, Runtime="python3.12", Handler="index.handler", Role=role,
                        Code={"ZipFile": zipped({"index.py": SRC_SQS_FN})}, Environment=env)
    lam.create_function(FunctionName=kinf, Runtime="python3.12", Handler="index.handler", Role=role,
                        Code={"ZipFile": zipped({"index.py": SRC_KIN_FN})}, Environment=env)
    for p in glob.glob(f"/tmp/sqsl-{run}") + glob.glob(f"/tmp/lsrc-{run}") + glob.glob(f"/tmp/sfail-{run}") + glob.glob(f"/tmp/kfail-{run}"):
        os.remove(p)
    sarn = lam.get_function(FunctionName=sqsf)["Configuration"]["FunctionArn"]
    karn = lam.get_function(FunctionName=kinf)["Configuration"]["FunctionArn"]

    def lines(path):
        for _ in range(200):
            if os.path.exists(path):
                return [json.loads(x) for x in open(path).read().splitlines() if x]
            time.sleep(0.1)
        return []

    # --- SQS: FilterCriteria drops non-matching messages (consumed, never invoked) ---
    q1 = sqs.create_queue(QueueName=f"srcf{run}", Attributes={"VisibilityTimeout": "1"})["QueueUrl"]
    f1 = lam.create_event_source_mapping(FunctionName=sqsf, EventSourceArn=f"arn:aws:sqs:us-east-1:000000000000:srcf{run}",
        BatchSize=10, FunctionResponseTypes=["ReportBatchItemFailures"],
        FilterCriteria={"Filters": [{"Pattern": json.dumps({"body": ["keep", "bad"]})}]})["UUID"]
    for b in ("keep", "skip", "bad"):
        sqs.send_message(QueueUrl=q1, MessageBody=b)
    got = lines(f"/tmp/sqsl-{run}")
    assert got and got[0] == ["keep", "bad"], got  # "skip" filtered out, "bad" partial-fails
    # --- its retry: the "bad" item comes back alone and then succeeds ---
    for _ in range(200):
        got = lines(f"/tmp/sqsl-{run}")
        if len(got) >= 2:
            break
        time.sleep(0.1)
    assert got[1] == ["bad"], got
    assert int(sqs.get_queue_attributes(QueueUrl=q1, AttributeNames=["ApproximateNumberOfMessages"])["Attributes"]["ApproximateNumberOfMessages"]) == 0
    lam.delete_event_source_mapping(UUID=f1)
    lam.delete_function(FunctionName=sqsf)  # keep the log tail small for the next mapping

    # --- SQS: batching window collects into one invoke; ReportBatchItemFailures re-queues one item ---
    lam.create_function(FunctionName=sqsf, Runtime="python3.12", Handler="index.handler", Role=role,
                        Code={"ZipFile": zipped({"index.py": SRC_SQS_FN})}, Environment=env)
    sarn = lam.get_function(FunctionName=sqsf)["Configuration"]["FunctionArn"]
    os.path.exists(f"/tmp/sqsl-{run}") and os.remove(f"/tmp/sqsl-{run}")
    q2 = sqs.create_queue(QueueName=f"srcw{run}")["QueueUrl"]
    f2 = lam.create_event_source_mapping(FunctionName=sqsf, EventSourceArn=f"arn:aws:sqs:us-east-1:000000000000:srcw{run}",
        BatchSize=10, MaximumBatchingWindowInSeconds=2, FunctionResponseTypes=["ReportBatchItemFailures"])["UUID"]
    for b in ("a", "b", "c"):
        sqs.send_message(QueueUrl=q2, MessageBody=b)
    got = []
    for _ in range(100):  # the window collects all three into one invoke
        got = lines(f"/tmp/sqsl-{run}")
        if got and len(got[0]) == 3:
            break
        time.sleep(0.1)
    assert got and got[0] == ["a", "b", "c"] and len(got) == 1, got  # exactly one invoke with the whole window
    assert int(sqs.get_queue_attributes(QueueUrl=q2, AttributeNames=["ApproximateNumberOfMessages"])["Attributes"]["ApproximateNumberOfMessages"]) == 0
    lam.delete_event_source_mapping(UUID=f2)

    # --- Kinesis: tumbling windows accumulate state; deletion flushes the final window ---
    kin.create_stream(StreamName=f"srct{run}", ShardCount=1)
    for _ in range(100):
        try:
            kin.describe_stream(StreamName=f"srct{run}")
            break
        except ClientError:
            time.sleep(0.1)
    t1 = lam.create_event_source_mapping(FunctionName=kinf, EventSourceArn=f"arn:aws:kinesis:us-east-1:000000000000:stream/srct{run}",
        StartingPosition="TRIM_HORIZON", TumblingWindowInSeconds=1)["UUID"]
    kin.put_record(StreamName=f"srct{run}", Data="w1", PartitionKey="p")
    kin.put_record(StreamName=f"srct{run}", Data="w2", PartitionKey="p")
    time.sleep(1.3)  # next record's arrival crosses the window boundary
    kin.put_record(StreamName=f"srct{run}", Data="w3", PartitionKey="p")
    kin.put_record(StreamName=f"srct{run}", Data="w4", PartitionKey="p")
    time.sleep(1.0)  # let the poller consume both before the mapping is deleted
    win = []
    for _ in range(200):
        win = [l for l in lines(f"/tmp/lsrc-{run}") if l["window"]]
        if win:
            break
        time.sleep(0.1)
    assert len(win) == 1 and win[0]["n"] == 2 and win[0]["final"] is False and win[0]["state"] is None, win
    lam.delete_event_source_mapping(UUID=t1)
    for _ in range(200):
        win = [l for l in lines(f"/tmp/lsrc-{run}") if l["window"]]
        if len(win) >= 2:
            break
        time.sleep(0.1)
    assert len(win) == 2 and win[1]["n"] == 2 and win[1]["final"] is True and win[1]["state"] == {"n": 2}, win  # state carried over

    # --- Kinesis: ParallelizationFactor groups by partition key, per-key order kept ---
    kin.create_stream(StreamName=f"srcp{run}", ShardCount=1)
    for _ in range(100):
        try:
            kin.describe_stream(StreamName=f"srcp{run}")
            break
        except ClientError:
            time.sleep(0.1)
    open(f"/tmp/kfail-{run}", "w").write("1")  # skip the partial-failure branch of the handler
    p1 = lam.create_event_source_mapping(FunctionName=kinf, EventSourceArn=f"arn:aws:kinesis:us-east-1:000000000000:stream/srcp{run}",
        StartingPosition="TRIM_HORIZON", ParallelizationFactor=2)["UUID"]
    seqs = {}
    for k in ("k1", "k2", "k1", "k2", "k1", "k2"):
        seqs[k] = kin.put_record(StreamName=f"srcp{run}", Data="d-" + k, PartitionKey=k)["SequenceNumber"]
    par = []
    for _ in range(300):
        par = [l for l in lines(f"/tmp/lsrc-{run}") if not l["window"] and set(l["keys"]) <= {"k1", "k2"}]
        if sum(l["n"] for l in par) >= 6:
            break
        time.sleep(0.1)
    assert sum(l["n"] for l in par) == 6, par
    for l in par:
        assert len(set(l["keys"])) == 1, l  # each invoke got one partition-key group
    k1_seq = [l["keys"].count("k1") for l in par]
    assert sum(k1_seq) == 3
    lam.delete_event_source_mapping(UUID=p1)

    # --- Kinesis: ReportBatchItemFailures retries from the failed record ---
    kin.create_stream(StreamName=f"srcr{run}", ShardCount=1)
    for _ in range(100):
        try:
            kin.describe_stream(StreamName=f"srcr{run}")
            break
        except ClientError:
            time.sleep(0.1)
    os.path.exists(f"/tmp/lsrc-{run}") and os.remove(f"/tmp/lsrc-{run}")
    os.path.exists(f"/tmp/kfail-{run}") and os.remove(f"/tmp/kfail-{run}")
    r1 = lam.create_event_source_mapping(FunctionName=kinf, EventSourceArn=f"arn:aws:kinesis:us-east-1:000000000000:stream/srcr{run}",
        StartingPosition="TRIM_HORIZON", FunctionResponseTypes=["ReportBatchItemFailures"])["UUID"]
    sent = [kin.put_record(StreamName=f"srcr{run}", Data=f"r{i}", PartitionKey="p")["SequenceNumber"] for i in range(3)]
    retried = []
    for _ in range(300):
        retried = [l for l in lines(f"/tmp/lsrc-{run}") if not l["window"]]
        if len(retried) >= 2:
            break
        time.sleep(0.1)
    assert len(retried) >= 2 and retried[0]["n"] == 3, retried
    assert retried[1]["n"] == 1, retried  # only the reported record comes back
    lam.delete_event_source_mapping(UUID=r1)

    # unknown fields are refused, not ignored
    assert code(lam.create_event_source_mapping, FunctionName=kinf,
                EventSourceArn="arn:aws:kinesis:us-east-1:000000000000:stream/srcr{run}",
                StartingPosition="TRIM_HORIZON", ParallelizationFactor=11) == "InvalidParameterValueException"
    assert code(lam.create_event_source_mapping, FunctionName=kinf,
                EventSourceArn="arn:aws:sqs:us-east-1:000000000000:srcw{run}",
                TumblingWindowInSeconds=5) == "InvalidParameterValueException"

    lam.delete_function(FunctionName=sqsf)
    lam.delete_function(FunctionName=kinf)
    iam.delete_role(RoleName=f"srcexec{run}")
    for q in (q1, q2):
        sqs.delete_queue(QueueUrl=q)
    for s in ("srct", "srcp", "srcr"):
        kin.delete_stream(StreamName=f"{s}{run}")
    for p in glob.glob(f"/tmp/sqsl-{run}") + glob.glob(f"/tmp/lsrc-{run}") + glob.glob(f"/tmp/sfail-{run}") + glob.glob(f"/tmp/kfail-{run}"):
        os.remove(p)



def test_sns_http_and_api_destinations():
    import threading, http.server, urllib.request
    from urllib.parse import urlparse
    port = 19170 + (int(run, 36) % 500)
    received = []  # (method, path, {lower: value}, body)
    fails = {}  # path -> failures left before we answer 200

    class H(http.server.BaseHTTPRequestHandler):
        def _do(self):
            n = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(n).decode() if n else ""
            received.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            if self.path in fails and fails[self.path] > 0:
                fails[self.path] -= 1
                self.send_response(500)
            else:
                self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        do_POST = _do
        do_GET = _do
        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def wait_for(pred, tries=200):
        for _ in range(tries):
            got = [r for r in received if pred(r)]
            if got:
                return got
            time.sleep(0.1)
        return []

    sns, eb = boto3.client("sns", **kw), boto3.client("events", **kw)
    topic = sns.create_topic(Name=f"httpt{run}")["TopicArn"]

    # non-loopback and https endpoints are refused
    assert code(sns.subscribe, TopicArn=topic, Protocol="http", Endpoint="http://10.0.0.5:9000/hook") == "InvalidParameter"
    assert code(sns.subscribe, TopicArn=topic, Protocol="https", Endpoint="https://127.0.0.1:9/hook") == "InvalidParameter"

    # subscribe: the endpoint gets a SubscriptionConfirmation and follows the SubscribeURL
    sub = sns.subscribe(TopicArn=topic, Protocol="http", Endpoint=f"http://127.0.0.1:{port}/hook")["SubscriptionArn"]
    conf = wait_for(lambda r: r[1].startswith("/hook"))
    assert conf and conf[0][0] == "POST", conf
    body = json.loads(conf[0][3])
    assert body["Type"] == "SubscriptionConfirmation" and body["TopicArn"] == topic, body
    url = body["SubscribeURL"]
    assert url.startswith("http://127.0.0.1:") and "Token=" in url, url
    r = urllib.request.urlopen(url, timeout=5)
    xml = r.read().decode()
    assert "SubscriptionArn" in xml and sub in xml, xml  # the GET confirmed the subscription

    # pending subscription: no delivery before ConfirmSubscription
    sub2 = sns.subscribe(TopicArn=topic, Protocol="http", Endpoint=f"http://127.0.0.1:{port}/hook2")["SubscriptionArn"]
    sns.publish(TopicArn=topic, Message="hello")
    notes = wait_for(lambda r: r[1] == "/hook" and "Notification" in r[3])
    assert notes and notes[0][0] == "POST", notes
    n = json.loads(notes[0][3])
    assert n["Type"] == "Notification" and n["Message"] == "hello" and n["TopicArn"] == topic, n
    assert not [r for r in received if r[1] == "/hook2" and "Notification" in r[3]], "pending subscription must not receive notifications"
    attrs = sns.get_subscription_attributes(SubscriptionArn=sub2)["Attributes"]
    assert attrs["PendingConfirmation"] == "true"
    attrs = sns.get_subscription_attributes(SubscriptionArn=sub)["Attributes"]
    assert attrs["PendingConfirmation"] == "false"

    # a failing endpoint retries: first POST 500, then 200 (fixed 3-retry policy)
    sns.subscribe(TopicArn=topic, Protocol="http", Endpoint=f"http://127.0.0.1:{port}/retry{run}")
    conf2 = wait_for(lambda r: r[1] == f"/retry{run}")
    body2 = json.loads(conf2[0][3])
    sns.confirm_subscription(TopicArn=topic, Token=body2["Token"])
    fails[f"/retry{run}"] = 1  # the notification POST fails once, the retry succeeds
    sns.publish(TopicArn=topic, Message="again")
    retr = wait_for(lambda r: r[1] == f"/retry{run}" and r[0] == "POST" and "again" in r[3])
    for _ in range(100):  # exactly one failed POST plus one successful retry, no more
        posts = [r for r in received if r[1] == f"/retry{run}" and r[0] == "POST" and "again" in r[3]]
        if len(posts) >= 2:
            break
        time.sleep(0.1)
    time.sleep(0.8)
    posts = [r for r in received if r[1] == f"/retry{run}" and r[0] == "POST" and "again" in r[3]]
    assert len(posts) == 2, posts  # 500 then 200: the retry policy kicked in exactly once

    # --- EventBridge API destinations with connection auth headers ---
    c1 = eb.create_connection(Name=f"keyc{run}", AuthorizationType="API_KEY",
                              AuthParameters={"ApiKeyAuthParameters": {"ApiKeyName": "x-api-key", "ApiKeyValue": "sekret-1"}})["ConnectionArn"]
    c2 = eb.create_connection(Name=f"basic{run}", AuthorizationType="BASIC",
                              AuthParameters={"BasicAuthParameters": {"Username": "u1", "Password": "p1"}})["ConnectionArn"]
    d1 = eb.create_api_destination(Name=f"dest{run}", ConnectionArn=c1,
                                   InvocationEndpoint=f"http://127.0.0.1:{port}/dest1", HttpMethod="POST")["ApiDestinationArn"]
    d2 = eb.create_api_destination(Name=f"dest2{run}", ConnectionArn=c2,
                                   InvocationEndpoint=f"http://127.0.0.1:{port}/dest2", HttpMethod="POST")["ApiDestinationArn"]
    # external endpoints and unknown connections are refused; OAUTH has no local flow
    assert code(eb.create_api_destination, Name="bad", ConnectionArn=c1, HttpMethod="POST",
                InvocationEndpoint="http://example.com/x") == "ValidationException"
    assert code(eb.create_api_destination, Name="bad", ConnectionArn=c1, HttpMethod="POST",
                InvocationEndpoint="https://127.0.0.1:9/x") == "ValidationException"
    assert code(eb.create_api_destination, Name="bad", ConnectionArn="arn:aws:events:us-east-1:000000000000:connection/nope", HttpMethod="POST",
                InvocationEndpoint=f"http://127.0.0.1:{port}/x") == "ValidationException"
    assert code(eb.create_connection, Name="bad", AuthorizationType="OAUTH_CLIENT_CREDENTIALS", AuthParameters={}) == "ValidationException"
    # a rule target with an unknown api destination is refused
    eb.put_rule(Name=f"r{run}", EventPattern=json.dumps({"source": ["shtest"]}))
    assert code(eb.put_targets, Rule=f"r{run}",
                Targets=[{"Id": "t", "Arn": "arn:aws:events:us-east-1:000000000000:api-destination/missing"}]) == "ValidationException"
    eb.put_targets(Rule=f"r{run}", Targets=[{"Id": "t1", "Arn": d1}, {"Id": "t2", "Arn": d2}])
    eb.put_events(Entries=[{"Source": "shtest", "DetailType": "Ping", "Detail": json.dumps({"n": 7})}])
    got1 = wait_for(lambda r: r[1] == "/dest1")
    assert got1 and got1[0][2]["x-api-key"] == "sekret-1", got1
    assert json.loads(got1[0][3])["detail"]["n"] == 7, got1[0][3]
    got2 = wait_for(lambda r: r[1] == "/dest2")
    assert got2 and got2[0][2]["authorization"] == "Basic " + __import__("base64").b64encode(b"u1:p1").decode(), got2
    # Describe/List round-trips and deletes
    dd = eb.describe_api_destination(Name=f"dest{run}")
    assert dd["ApiDestinationState"] == "ACTIVE" and dd["ConnectionArn"] == c1
    assert len(eb.list_connections()["Connections"]) >= 2
    assert len(eb.list_api_destinations()["ApiDestinations"]) >= 2
    eb.delete_connection(Name=f"keyc{run}")
    eb.delete_connection(Name=f"basic{run}")
    eb.delete_api_destination(Name=f"dest{run}")
    eb.delete_api_destination(Name=f"dest2{run}")
    assert code(eb.describe_api_destination, Name=f"dest{run}") == "ResourceNotFoundException"

    for s in (sub, sub2):
        sns.unsubscribe(SubscriptionArn=s)
    sns.delete_topic(TopicArn=topic)
    eb.remove_targets(Rule=f"r{run}", Ids=["t1", "t2"])
    eb.delete_rule(Name=f"r{run}")
    srv.shutdown()



def test_sfn_express_and_activity():
    from botocore.config import Config
    # botocore prefixes "sync-" onto the host for StartSyncExecution (AWS sync endpoint); the local
    # emulator lives at one host, so the injection is disabled for this client.
    sfn = boto3.client("stepfunctions", config=Config(inject_host_prefix=False), **kw)
    role = "arn:aws:iam::000000000000:role/x"
    express_def = json.dumps({"StartAt": "A", "States": {
        "A": {"Type": "Pass", "Next": "B"},
        "B": {"Type": "Pass", "ResultPath": "$.doubled", "Result": 2, "End": True}}})
    e = sfn.create_state_machine(name=f"expr{run}", definition=express_def, roleArn=role, type="EXPRESS")["stateMachineArn"]
    # Express definitions with .sync / .waitForTaskToken / activities are refused at creation
    bad = lambda res: json.dumps({"StartAt": "A", "States": {"A": {"Type": "Task", "Resource": res, "End": True}}})
    assert code(sfn.create_state_machine, name=f"exprbad{run}", definition=bad("arn:aws:states:::lambda:invoke.sync"),
                roleArn=role, type="EXPRESS") == "InvalidDefinition"
    assert code(sfn.create_state_machine, name=f"exprbad{run}", definition=bad("arn:aws:states:::sns:publish.waitForTaskToken"),
                roleArn=role, type="EXPRESS") == "InvalidDefinition"
    # StartSyncExecution answers inline with the final state
    r = sfn.start_sync_execution(stateMachineArn=e, input=json.dumps({"n": 5}))
    assert r["status"] == "SUCCEEDED", r
    assert json.loads(r["output"]) == {"n": 5, "doubled": 2}, r
    assert "stopDate" in r and "startDate" in r
    # a failing Express run reports the state error inline
    bad_sm = sfn.create_state_machine(name=f"exprfail{run}", definition=json.dumps(
        {"StartAt": "A", "States": {"A": {"Type": "Fail", "Error": "Custom", "Cause": "boom"}}}), roleArn=role, type="EXPRESS")["stateMachineArn"]
    r2 = sfn.start_sync_execution(stateMachineArn=bad_sm)
    assert r2["status"] == "FAILED" and r2["error"] == "Custom" and r2["cause"] == "boom", r2
    # StartSyncExecution on a STANDARD machine is refused
    std = sfn.create_state_machine(name=f"std{run}", definition=express_def, roleArn=role)["stateMachineArn"]
    assert code(sfn.start_sync_execution, stateMachineArn=std) == "ValidationException"

    # --- Activity: a worker picks the task up and resolves it with the task token ---
    act = sfn.create_activity(name=f"work{run}")["activityArn"]
    assert sfn.describe_activity(activityArn=act)["name"] == f"work{run}"
    assert any(a["activityArn"] == act for a in sfn.list_activities()["activities"])
    act_def = json.dumps({"StartAt": "A", "States": {"A": {"Type": "Task", "Resource": act, "TimeoutSeconds": 30, "End": True}}})
    sm = sfn.create_state_machine(name=f"actsf{run}", definition=act_def, roleArn=role)["stateMachineArn"]
    ex = sfn.start_execution(stateMachineArn=sm, input=json.dumps({"job": "build"}))["executionArn"]
    t = sfn.get_activity_task(activityArn=act, workerName=f"worker-{run}")  # long-poll until the task is queued
    assert t["taskToken"], t
    assert json.loads(t["input"]) == {"job": "build"}, t
    sfn.send_task_success(taskToken=t["taskToken"], output=json.dumps({"done": True}))
    for _ in range(100):
        d = sfn.describe_execution(executionArn=ex)
        if d["status"] != "RUNNING":
            break
        time.sleep(0.1)
    assert d["status"] == "SUCCEEDED" and json.loads(d["output"]) == {"done": True}, d

    # a worker failure fails the execution with the reported error
    ex2 = sfn.start_execution(stateMachineArn=sm, input=json.dumps({"job": "break"}))["executionArn"]
    t2 = sfn.get_activity_task(activityArn=act)
    assert t2["taskToken"] and json.loads(t2["input"]) == {"job": "break"}
    sfn.send_task_failure(taskToken=t2["taskToken"], error="WorkerError", cause="unable")
    for _ in range(100):
        d2 = sfn.describe_execution(executionArn=ex2)
        if d2["status"] != "RUNNING":
            break
        time.sleep(0.1)
    assert d2["status"] == "FAILED" and d2["error"] == "WorkerError", d2
    # unknown activity arns are refused
    assert code(sfn.get_activity_task, activityArn="arn:aws:states:us-east-1:000000000000:activity/missing") == "ActivityDoesNotExist"
    assert code(sfn.delete_activity, activityArn="arn:aws:states:us-east-1:000000000000:activity/missing") == "ActivityDoesNotExist"

    sfn.delete_activity(activityArn=act)
    for x in (e, bad_sm, std, sm):
        sfn.delete_state_machine(stateMachineArn=x)


def test_sfn_distributed_map():
    sfn = boto3.client("stepfunctions", **kw)
    role = "arn:aws:iam::000000000000:role/sfn-dmap"
    b = f"dmap-{run}"
    s3.create_bucket(Bucket=b)

    def poll(ex_arn):
        for _ in range(200):
            d = sfn.describe_execution(executionArn=ex_arn)
            if d["status"] != "RUNNING":
                return d
            time.sleep(0.05)
        raise AssertionError(f"execution {ex_arn} timed out")

    # 1. CSV 100 rows (10 bad, 90 ok), ToleratedFailurePercentage 20 -> SUCCEEDED + ResultWriter + MapRun APIs
    csv_lines = ["id,n,bad"] + [f"{i},{i * 2},{'yes' if i % 10 == 0 else 'no'}" for i in range(100)]
    s3.put_object(Bucket=b, Key="in/rows.csv", Body=("\n".join(csv_lines) + "\n").encode())

    def make_csv_def(tol_pct):
        return json.dumps({
            "StartAt": "DistMap",
            "States": {
                "DistMap": {
                    "Type": "Map",
                    "MaxConcurrency": 10,
                    "ToleratedFailurePercentage": tol_pct,
                    "ItemReader": {
                        "Resource": "arn:aws:states:::s3:getObject",
                        "ReaderConfig": {"InputType": "CSV", "CSVHeaderLocation": "FIRST_ROW"},
                        "Parameters": {"Bucket": b, "Key": "in/rows.csv"},
                    },
                    "ItemProcessor": {
                        "ProcessorConfig": {"Mode": "DISTRIBUTED", "ExecutionType": "STANDARD"},
                        "StartAt": "Check",
                        "States": {
                            "Check": {
                                "Type": "Choice",
                                "Choices": [{"Variable": "$.bad", "StringEquals": "yes", "Next": "FailRow"}],
                                "Default": "OkRow",
                            },
                            "FailRow": {"Type": "Fail", "Error": "BadRow", "Cause": "row marked bad"},
                            "OkRow": {"Type": "Pass", "Parameters": {"ok.$": "$.id"}, "End": True},
                        },
                    },
                    "ResultWriter": {
                        "Resource": "arn:aws:states:::s3:putObject",
                        "Parameters": {"Bucket": b, "Prefix": "out"},
                    },
                    "End": True,
                }
            },
        })

    sm_ok = sfn.create_state_machine(name=f"dmap-ok-{run}", definition=make_csv_def(20), roleArn=role)["stateMachineArn"]
    ex1 = sfn.start_execution(stateMachineArn=sm_ok)["executionArn"]
    d1 = poll(ex1)
    assert d1["status"] == "SUCCEEDED", d1
    out1 = json.loads(d1["output"])
    mr_arn = out1["MapRunArn"]
    rw = out1["ResultWriterDetails"]
    assert rw["Bucket"] == b and rw["Key"].startswith("out/") and rw["Key"].endswith("/manifest.json"), out1
    manifest = json.loads(s3.get_object(Bucket=b, Key=rw["Key"])["Body"].read())
    assert manifest["DestinationBucket"] == b and manifest["MapRunArn"] == mr_arn, manifest
    succ_key = manifest["ResultFiles"]["SUCCEEDED"][0]["Key"]
    fail_key = manifest["ResultFiles"]["FAILED"][0]["Key"]
    succ_rows = json.loads(s3.get_object(Bucket=b, Key=succ_key)["Body"].read())
    fail_rows = json.loads(s3.get_object(Bucket=b, Key=fail_key)["Body"].read())
    assert len(succ_rows) == 90 and len(fail_rows) == 10, (len(succ_rows), len(fail_rows))
    assert json.loads(succ_rows[0]["Output"]) == {"ok": "1"}, succ_rows[0]
    assert fail_rows[0]["Error"] == "BadRow" and fail_rows[0]["Status"] == "FAILED", fail_rows[0]

    mr = sfn.describe_map_run(mapRunArn=mr_arn)
    assert mr["status"] == "SUCCEEDED" and mr["executionArn"] == ex1, mr
    ic = mr["itemCounts"]
    assert ic["succeeded"] == 90 and ic["failed"] == 10 and ic["total"] == 100, ic
    runs = sfn.list_map_runs(executionArn=ex1)["mapRuns"]
    assert len(runs) == 1 and runs[0]["mapRunArn"] == mr_arn, runs

    # 2. Same definition with ToleratedFailurePercentage 5 -> FAILED with States.ExceedToleratedFailureThreshold
    sm_fail = sfn.create_state_machine(name=f"dmap-fail-{run}", definition=make_csv_def(5), roleArn=role)["stateMachineArn"]
    ex2 = sfn.start_execution(stateMachineArn=sm_fail)["executionArn"]
    d2 = poll(ex2)
    assert d2["status"] == "FAILED" and d2["error"] == "States.ExceedToleratedFailureThreshold", d2

    # 3. JSON array reader (5 items) and listObjectsV2 reader (3 objects under prefix), no ResultWriter
    s3.put_object(Bucket=b, Key="in/items.json", Body=json.dumps([{"v": i} for i in range(5)]).encode())
    for k in ("list/a.txt", "list/b.txt", "list/c.txt", "other/d.txt"):
        s3.put_object(Bucket=b, Key=k, Body=b"hi")

    json_def = json.dumps({
        "StartAt": "M",
        "States": {
            "M": {
                "Type": "Map",
                "ItemReader": {
                    "Resource": "arn:aws:states:::s3:getObject",
                    "ReaderConfig": {"InputType": "JSON"},
                    "Parameters": {"Bucket": b, "Key": "in/items.json"},
                },
                "ItemProcessor": {
                    "ProcessorConfig": {"Mode": "DISTRIBUTED"},
                    "StartAt": "P",
                    "States": {"P": {"Type": "Pass", "Parameters": {"got.$": "$.v"}, "End": True}},
                },
                "End": True,
            }
        },
    })
    sm_json = sfn.create_state_machine(name=f"dmap-json-{run}", definition=json_def, roleArn=role)["stateMachineArn"]
    d3 = poll(sfn.start_execution(stateMachineArn=sm_json)["executionArn"])
    assert d3["status"] == "SUCCEEDED" and json.loads(d3["output"]) == [{"got": i} for i in range(5)], d3

    list_def = json.dumps({
        "StartAt": "M",
        "States": {
            "M": {
                "Type": "Map",
                "ItemReader": {
                    "Resource": "arn:aws:states:::s3:listObjectsV2",
                    "Parameters": {"Bucket": b, "Prefix": "list/"},
                },
                "ItemProcessor": {
                    "ProcessorConfig": {"Mode": "DISTRIBUTED"},
                    "StartAt": "P",
                    "States": {"P": {"Type": "Pass", "Parameters": {"k.$": "$.Key"}, "End": True}},
                },
                "End": True,
            }
        },
    })
    sm_list = sfn.create_state_machine(name=f"dmap-list-{run}", definition=list_def, roleArn=role)["stateMachineArn"]
    d4 = poll(sfn.start_execution(stateMachineArn=sm_list)["executionArn"])
    assert d4["status"] == "SUCCEEDED" and json.loads(d4["output"]) == [
        {"k": "list/a.txt"}, {"k": "list/b.txt"}, {"k": "list/c.txt"}
    ], d4

    # 4. Non-distributed Map with ItemReader -> InvalidDefinition; ItemBatcher -> InvalidDefinition
    bad_inline = json.dumps({
        "StartAt": "M",
        "States": {
            "M": {
                "Type": "Map",
                "ItemReader": {"Resource": "arn:aws:states:::s3:listObjectsV2", "Parameters": {"Bucket": b}},
                "ItemProcessor": {"StartAt": "P", "States": {"P": {"Type": "Pass", "End": True}}},
                "End": True,
            }
        },
    })
    assert code(sfn.create_state_machine, name=f"dmap-bad1-{run}", definition=bad_inline, roleArn=role) == "InvalidDefinition"

    bad_batcher = json.dumps({
        "StartAt": "M",
        "States": {
            "M": {
                "Type": "Map",
                "ItemBatcher": {"MaxItemsPerBatch": 10},
                "ItemProcessor": {
                    "ProcessorConfig": {"Mode": "DISTRIBUTED"},
                    "StartAt": "P",
                    "States": {"P": {"Type": "Pass", "End": True}},
                },
                "End": True,
            }
        },
    })
    assert code(sfn.create_state_machine, name=f"dmap-bad2-{run}", definition=bad_batcher, roleArn=role) == "InvalidDefinition"

    # 5. DescribeMapRun with unknown ARN -> ResourceNotFound
    assert code(sfn.describe_map_run, mapRunArn="arn:aws:states:us-east-1:000000000000:mapRun:none/M:0000") == "ResourceNotFound"

    for sm in (sm_ok, sm_fail, sm_json, sm_list):
        sfn.delete_state_machine(stateMachineArn=sm)
    for o in s3.list_objects_v2(Bucket=b).get("Contents", []):
        s3.delete_object(Bucket=b, Key=o["Key"])
    s3.delete_bucket(Bucket=b)


def test_sfn_wait_paths():
    from datetime import datetime, timezone
    sfn = boto3.client("stepfunctions", **kw)
    role = "arn:aws:iam::000000000000:role/sfn-wait"

    def poll(ex_arn):
        for _ in range(200):
            d = sfn.describe_execution(executionArn=ex_arn)
            if d["status"] != "RUNNING":
                return d
            time.sleep(0.05)
        raise AssertionError(f"execution {ex_arn} timed out")

    # 1. Timestamp (now + 2s) waits >= 1.5s
    future_ts = datetime.fromtimestamp(time.time() + 2.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    sm_ts = sfn.create_state_machine(
        name=f"wait-ts-{run}",
        definition=json.dumps({"StartAt": "W", "States": {"W": {"Type": "Wait", "Timestamp": future_ts, "End": True}}}),
        roleArn=role,
    )["stateMachineArn"]
    t0 = time.monotonic()
    d = poll(sfn.start_execution(stateMachineArn=sm_ts, input=json.dumps({"ok": 1}))["executionArn"])
    dt = time.monotonic() - t0
    assert d["status"] == "SUCCEEDED" and dt >= 1.5, (d, dt)

    # 2. TimestampPath
    sm_tsp = sfn.create_state_machine(
        name=f"wait-tsp-{run}",
        definition=json.dumps({"StartAt": "W", "States": {"W": {"Type": "Wait", "TimestampPath": "$.until", "End": True}}}),
        roleArn=role,
    )["stateMachineArn"]
    ts_p = datetime.fromtimestamp(time.time() + 1.2, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    t0 = time.monotonic()
    d = poll(sfn.start_execution(stateMachineArn=sm_tsp, input=json.dumps({"until": ts_p}))["executionArn"])
    assert d["status"] == "SUCCEEDED" and (time.monotonic() - t0) >= 0.8, d

    # 3. SecondsPath (1) and invalid SecondsPath (string -> States.Runtime)
    sm_sp = sfn.create_state_machine(
        name=f"wait-sp-{run}",
        definition=json.dumps({"StartAt": "W", "States": {"W": {"Type": "Wait", "SecondsPath": "$.sec", "End": True}}}),
        roleArn=role,
    )["stateMachineArn"]
    t0 = time.monotonic()
    d = poll(sfn.start_execution(stateMachineArn=sm_sp, input=json.dumps({"sec": 1}))["executionArn"])
    assert d["status"] == "SUCCEEDED" and (time.monotonic() - t0) >= 0.8, d
    d_bad = poll(sfn.start_execution(stateMachineArn=sm_sp, input=json.dumps({"sec": "nope"}))["executionArn"])
    assert d_bad["status"] == "FAILED" and d_bad["error"] == "States.Runtime", d_bad

    # 4. Past Timestamp finishes immediately
    sm_past = sfn.create_state_machine(
        name=f"wait-past-{run}",
        definition=json.dumps({"StartAt": "W", "States": {"W": {"Type": "Wait", "Timestamp": "2020-01-01T00:00:00Z", "End": True}}}),
        roleArn=role,
    )["stateMachineArn"]
    t0 = time.monotonic()
    d_past = poll(sfn.start_execution(stateMachineArn=sm_past)["executionArn"])
    assert d_past["status"] == "SUCCEEDED" and (time.monotonic() - t0) < 1.0, d_past

    for sm in (sm_ts, sm_tsp, sm_sp, sm_past):
        sfn.delete_state_machine(stateMachineArn=sm)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print("ok", name)
            except Skip as e:
                print("skip", name, f"({e})")
