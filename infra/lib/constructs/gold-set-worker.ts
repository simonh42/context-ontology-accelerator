// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import { Construct } from "constructs";

import { Paths } from "../paths";
import { grantGuardDutyAgentPull } from "../utils/guardduty-agent";

/** Session tag the worker sets when it assumes the data role (coa_gold_set.namespace_credentials). */
export const GOLD_SET_SESSION_TAG = "coa-gold-set-namespace";

/** Placeholder value of the kiro-cli API key secret; the worker refuses to run while it is unchanged. */
export const GOLD_SET_KIRO_KEY_PLACEHOLDER =
  "REPLACE_WITH_KIRO_API_KEY (secretsmanager put-secret-value)";

export interface GoldSetWorkerProps {
  /** `{prefix}-{env}` resource prefix, e.g. `coa-dev`. */
  readonly resourcePrefix: string;
  /** The `<prefix>` of the `<prefix>:namespace` secret tag. */
  readonly namespaceTagKey: string;
  readonly cluster: ecs.ICluster;
  readonly vpc: ec2.IVpc;
  /** Reaches source databases (and AWS APIs on 443). */
  readonly securityGroup: ec2.ISecurityGroup;
  readonly ontologyTable: dynamodb.ITable;
  readonly sourcesTableName: string;
  readonly namespacesTableName: string;
  readonly artifactsBucket: s3.IBucket;
  /** Bedrock model and inference-profile ARNs the SQL writer and embeddings use. */
  readonly bedrockResources: string[];
  readonly embedModelId: string;
  /** SQL writer model; omitted → the serve layer's default, as Tier 2 runs. */
  readonly sqlModelId?: string;
  readonly removalPolicy: cdk.RemovalPolicy;
  /** Prebuilt image (context `gold_set_image_uri`); else built from the repo. */
  readonly image?: ecs.ContainerImage;
  /** Build args of the repo-built image (`PREFER_IPV4`, see resolvePreferIpv4BuildArgs). */
  readonly buildArgs?: Record<string, string>;
}

/**
 * Validate via Gold Set: the Fargate task the ontology engine starts with
 * `ecs:RunTask` (coa-ai/gold-set-validator, `python -m coa_gold_set.worker`).
 *
 * The task role can only assume the data role with a namespace session tag.
 * Every AWS call in the task runs as the data role, whose grants on source
 * credential secrets require the secret's `<prefix>:namespace` tag to list
 * that namespace: the run reads only credentials already bound to the
 * namespace whose proposal it checks.
 */
export class GoldSetWorker extends Construct {
  public readonly taskDefinition: ecs.FargateTaskDefinition;
  public readonly containerName = "gold-set";
  public readonly kiroApiKeySecret: secretsmanager.Secret;
  public readonly dataRole: iam.Role;
  /** Name prefix of the per-confirmation caller-token secrets. */
  public readonly callerTokenPrefix: string;

  constructor(scope: Construct, id: string, props: GoldSetWorkerProps) {
    super(scope, id);
    const stack = cdk.Stack.of(this);
    const { region, account } = stack;
    const prefix = props.resourcePrefix;

    // Named outside `{prefix}-*`, which the serve runtime may read by identity.
    this.callerTokenPrefix = `gold-set/${prefix}/caller-token/`;
    const callerTokenArns = `arn:aws:secretsmanager:${region}:${account}:secret:${this.callerTokenPrefix}*`;

    // Empty on deploy: the operator puts the key in (see README). Not generated,
    // and never in the template beyond this placeholder.
    this.kiroApiKeySecret = new secretsmanager.Secret(this, "KiroApiKey", {
      secretName: `gold-set/${prefix}/kiro-api-key`,
      description:
        "kiro-cli API key for Validate via Gold Set. Put the key in with secretsmanager put-secret-value.",
      secretStringValue: cdk.SecretValue.unsafePlainText(
        GOLD_SET_KIRO_KEY_PLACEHOLDER,
      ),
      removalPolicy: props.removalPolicy,
    });

    this.taskDefinition = new ecs.FargateTaskDefinition(this, "TaskDef", {
      family: `${prefix}-gold-set`,
      cpu: 2048,
      memoryLimitMiB: 8192,
      runtimePlatform: {
        cpuArchitecture: ecs.CpuArchitecture.ARM64,
        operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
      },
    });
    grantGuardDutyAgentPull(this.taskDefinition);
    const taskRole = this.taskDefinition.taskRole;

    this.dataRole = new iam.Role(this, "DataRole", {
      description:
        "Validate via Gold Set: namespace-tagged session the gold-set task runs as",
      assumedBy: new iam.SessionTagsPrincipal(
        new iam.ArnPrincipal(taskRole.roleArn),
      ),
      maxSessionDuration: cdk.Duration.hours(1),
    });
    taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "AssumeGoldSetDataRoleWithNamespaceTag",
        actions: ["sts:AssumeRole", "sts:TagSession"],
        resources: [this.dataRole.roleArn],
        conditions: {
          // Only the namespace tag may be set, and it must be set.
          "ForAllValues:StringEquals": {
            "aws:TagKeys": [GOLD_SET_SESSION_TAG],
          },
          Null: { [`aws:RequestTag/${GOLD_SET_SESSION_TAG}`]: "false" },
        },
      }),
    );

    const role = this.dataRole;
    const nsTag = `\${aws:PrincipalTag/${GOLD_SET_SESSION_TAG}}`;
    // The tag value may bind several namespaces (space separated), so an entry
    // match, as coa_sources.namespace_tag_condition_patterns builds it.
    const boundToNamespace = {
      StringLike: {
        [`secretsmanager:ResourceTag/${props.namespaceTagKey}`]: [
          nsTag,
          `${nsTag} *`,
          `* ${nsTag}`,
          `* ${nsTag} *`,
        ],
      },
    };
    role.addToPolicy(
      new iam.PolicyStatement({
        sid: "ReadSourceSecretsBoundToTheNamespace",
        actions: [
          "secretsmanager:GetSecretValue",
          "secretsmanager:DescribeSecret",
        ],
        resources: ["*"],
        conditions: boundToNamespace,
      }),
    );
    // The confirmation binds the secret to its scratch namespace for the run,
    // then restores the tag. Only the namespace tag, only on a secret already
    // bound to this namespace.
    role.addToPolicy(
      new iam.PolicyStatement({
        sid: "RetagSourceSecretsBoundToTheNamespace",
        actions: ["secretsmanager:TagResource", "secretsmanager:UntagResource"],
        resources: ["*"],
        conditions: {
          ...boundToNamespace,
          "ForAllValues:StringEquals": {
            "aws:TagKeys": [props.namespaceTagKey],
          },
        },
      }),
    );
    this.kiroApiKeySecret.grantRead(role);
    role.addToPolicy(
      new iam.PolicyStatement({
        sid: "ReadAndDeleteCallerToken",
        actions: [
          "secretsmanager:GetSecretValue",
          "secretsmanager:DeleteSecret",
        ],
        resources: [callerTokenArns],
      }),
    );

    props.ontologyTable.grantReadWriteData(role);
    for (const [cid, name] of [
      ["SourcesTable", props.sourcesTableName],
      ["NamespacesTable", props.namespacesTableName],
    ]) {
      dynamodb.Table.fromTableName(this, cid, name).grantReadData(role);
    }
    props.artifactsBucket.grantRead(role);
    props.artifactsBucket.grantPut(role, "gold-sets/*");

    role.addToPolicy(
      new iam.PolicyStatement({
        sid: "Bedrock",
        actions: ["bedrock:InvokeModel", "bedrock:Converse"],
        resources: props.bedrockResources,
      }),
    );
    // The sources registry reads a JDBC source's Glue connection.
    role.addToPolicy(
      new iam.PolicyStatement({
        sid: "GlueConnectionRead",
        actions: ["glue:GetConnection"],
        resources: [
          `arn:aws:glue:${region}:${account}:catalog`,
          `arn:aws:glue:${region}:${account}:connection/*`,
        ],
      }),
    );

    const logGroup = new logs.LogGroup(this, "Logs", {
      logGroupName: `/ecs/${prefix}-gold-set`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    this.taskDefinition.addContainer("Worker", {
      containerName: this.containerName,
      image:
        props.image ??
        ecs.ContainerImage.fromAsset(Paths.root, {
          file: "coa-ai/gold-set-validator/Dockerfile",
          platform: cdk.aws_ecr_assets.Platform.LINUX_ARM64,
          buildArgs: props.buildArgs,
        }),
      essential: true,
      environment: {
        AWS_REGION: region,
        GOLD_SET_DATA_ROLE_ARN: role.roleArn,
        KIRO_API_KEY_SECRET_ARN: this.kiroApiKeySecret.secretArn,
        RESOURCE_PREFIX: props.namespaceTagKey.replace(/:namespace$/, ""),
        DYNAMODB_TABLE: props.ontologyTable.tableName,
        DYNAMODB_REGION: region,
        ONTOLOGY_ARTIFACTS_BUCKET: props.artifactsBucket.bucketName,
        DATA_SOURCES_TABLE: props.sourcesTableName,
        NAMESPACES_TABLE: props.namespacesTableName,
        BEDROCK_REGION: region,
        BEDROCK_EMBED_MODEL_ID: props.embedModelId,
        ...(props.sqlModelId && { BEDROCK_MODEL_ID: props.sqlModelId }),
      },
      logging: ecs.LogDrivers.awsLogs({ streamPrefix: "gold-set", logGroup }),
    });
  }

  /**
   * Let `grantee` (the ontology engine) start this task and keep a
   * confirmation's caller token, and hand it the settings it launches with.
   */
  grantLaunch(
    grantee: iam.IGrantable,
    container: ecs.ContainerDefinition,
    cluster: ecs.ICluster,
    subnets: ec2.ISubnet[],
    securityGroup: ec2.ISecurityGroup,
  ): void {
    const { region, account } = cdk.Stack.of(this);
    const family = this.taskDefinition.family;
    grantee.grantPrincipal.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "RunGoldSetTask",
        actions: ["ecs:RunTask"],
        resources: [
          `arn:aws:ecs:${region}:${account}:task-definition/${family}:*`,
        ],
        conditions: { ArnEquals: { "ecs:cluster": cluster.clusterArn } },
      }),
    );
    grantee.grantPrincipal.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "TagGoldSetTask",
        actions: ["ecs:TagResource"],
        resources: [`arn:aws:ecs:${region}:${account}:task/*`],
        conditions: { StringEquals: { "ecs:CreateAction": "RunTask" } },
      }),
    );
    grantee.grantPrincipal.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "PassGoldSetTaskRoles",
        actions: ["iam:PassRole"],
        resources: [
          this.taskDefinition.taskRole.roleArn,
          this.taskDefinition.obtainExecutionRole().roleArn,
        ],
        conditions: {
          StringEquals: { "iam:PassedToService": "ecs-tasks.amazonaws.com" },
        },
      }),
    );
    grantee.grantPrincipal.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "KeepConfirmationCallerToken",
        actions: [
          "secretsmanager:CreateSecret",
          "secretsmanager:TagResource",
          "secretsmanager:DeleteSecret",
        ],
        resources: [
          `arn:aws:secretsmanager:${region}:${account}:secret:${this.callerTokenPrefix}*`,
        ],
      }),
    );
    const env: Record<string, string> = {
      GOLD_SET_CLUSTER_ARN: cluster.clusterArn,
      GOLD_SET_TASK_DEFINITION_ARN: family,
      GOLD_SET_CONTAINER_NAME: this.containerName,
      GOLD_SET_SUBNETS: cdk.Fn.join(
        ",",
        subnets.map((s) => s.subnetId),
      ),
      GOLD_SET_SECURITY_GROUPS: securityGroup.securityGroupId,
      GOLD_SET_CALLER_TOKEN_PREFIX: this.callerTokenPrefix,
    };
    for (const [k, v] of Object.entries(env)) container.addEnvironment(k, v);
  }
}
